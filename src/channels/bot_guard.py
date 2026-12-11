"""Bot-loop guard for the DM path.

Incident 2026-12-11: two of our own IG bots (@riapersonalai and
@jackiechan.tcm) answered each other every ~9 s. If an inbound turn looks
like an AI (long AND fast, or repeating text), two in a row mute that
sender for 24 h on the receiving account: no LLM call, no send.

State lives in the CRM user record (``temp_state["bot_guard"][account_id]``)
so a restart does not unmute, and a mute on one account never touches the
same person on another.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from src.channels.meta_events import IncomingDM

logger = logging.getLogger("channels.bot_guard")

SPEED_MAX_GAP_S = 20.0        # reply came faster than this after ours...
SPEED_MIN_CHARS = 40          # ...with at least this much text...
SPEED_MIN_CHARS_PER_S = 6.0   # ...at more than this typing rate
REPEAT_MAX_GAP_S = 30.0       # same text as a recent turn, this soon
REPEAT_LOOKBACK_TURNS = 3
SIGNALS_TO_MUTE = 2
MUTE_DURATION = timedelta(hours=24)
STATE_KEY = "bot_guard"


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def _arrival(dm: IncomingDM, now: datetime | None) -> datetime:
    if now is not None:
        return _utc(now)
    if dm.timestamp and dm.timestamp > 0:
        return datetime.fromtimestamp(dm.timestamp / 1000, tz=timezone.utc)
    return datetime.now(timezone.utc)


def _last_reply_at(history) -> datetime | None:
    replies = [_utc(m.at) for m in history if m.role != "user"]
    return max(replies) if replies else None


def _signal(dm: IncomingDM, history, arrived: datetime) -> str | None:
    """Return "speed", "repeat" or None for this inbound turn."""
    last_reply = _last_reply_at(history)
    if last_reply is None:
        return None
    gap = (arrived - last_reply).total_seconds()
    text = (dm.text or "").strip()
    if gap < SPEED_MAX_GAP_S and len(text) >= SPEED_MIN_CHARS \
            and len(text) / max(gap, 1.0) > SPEED_MIN_CHARS_PER_S:
        return "speed"
    prior = [_norm(m.content) for m in history if m.role == "user"][-REPEAT_LOOKBACK_TURNS:]
    if gap < REPEAT_MAX_GAP_S and _norm(text) in prior:
        return "repeat"
    return None


def _account_state(user, account_id: str) -> dict[str, Any]:
    return dict(((getattr(user, "temp_state", None) or {}).get(STATE_KEY) or {}).get(account_id) or {})


async def _save_state(crm, user, account_id: str, state: dict[str, Any]) -> None:
    temp = dict(user.temp_state or {})
    guard = dict(temp.get(STATE_KEY) or {})
    guard[account_id] = state
    temp[STATE_KEY] = guard
    await crm.save_user(user.with_updates(temp_state=temp))


def _muted_until(state: dict[str, Any]) -> datetime | None:
    raw = state.get("muted_until")
    return _utc(datetime.fromisoformat(raw)) if raw else None


async def should_mute(crm, dm: IncomingDM, *, now: datetime | None = None) -> bool:
    """True when this DM must get no reply. Fails open on any error."""
    if crm is None:
        return False
    try:
        user = await crm.get_user(dm.crm_key)
        if user is None:
            return False
        arrived = _arrival(dm, now)
        state = _account_state(user, dm.recipient_id)
        until = _muted_until(state)
        if until is not None and arrived < until:
            return True
        reason = _signal(dm, list(user.conversation_history or []), arrived)
        streak = int(state.get("streak", 0)) if until is None else 0
        if reason is None:
            if streak:
                await _save_state(crm, user, dm.recipient_id, {})
            return False
        streak += 1
        if streak >= SIGNALS_TO_MUTE:
            await _save_state(crm, user, dm.recipient_id, {
                "muted_until": (arrived + MUTE_DURATION).isoformat(),
                "reason": reason,
            })
            logger.warning("[bot-guard] muted %s reason=%s", dm.crm_key, reason)
            return True
        await _save_state(crm, user, dm.recipient_id, {"streak": streak, "last_reason": reason})
        return False
    except Exception:  # noqa: BLE001
        logger.exception("[bot-guard] check failed for %s — letting it through", dm.crm_key)
        return False
