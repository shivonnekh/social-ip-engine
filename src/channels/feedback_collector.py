"""Collect product feedback from DMs into a Notion database.

One small LLM call decides whether an inbound DM is feedback about the
product; if so a row lands in the configured Notion DB. Runs entirely in a
background task so the DM reply is never delayed or altered by it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Final, Sequence

from src.channels import dock_notify, meta_client
from src.ips.registry import FeedbackConfig

logger = logging.getLogger("channels.feedback")

PRODUCTS: Final[frozenset[str]] = frozenset({"RiaBiz", "Ria", "AirHub Creator", "Other"})
KINDS: Final[frozenset[str]] = frozenset({"Idea", "Bug", "Complaint", "Praise", "Other"})
CHANNEL_DM: Final[str] = "Instagram DM"
MESSAGE_LIMIT: Final[int] = 1900
_CLASSIFY_MAX_TOKENS: Final[int] = 600  # headroom for reasoning models
_RECENT_TURNS: Final[int] = 4
_MAX_SEEN: Final[int] = 2000

_SYSTEM: Final[str] = (
    "You triage Instagram DMs sent to Ria's account, which mostly serves business "
    "owners. Decide if the latest user message is FEEDBACK: an opinion, suggestion, "
    "bug report, complaint or praise about RiaBiz, Ria or AirHub Creator. Questions, "
    "greetings, small talk and task requests are NOT feedback. product: \"RiaBiz\" "
    "for business pages, listings, enquiries, bookings, the owner app or console "
    "(unnamed = RiaBiz); \"Ria\" when it is about the personal assistant; "
    "\"AirHub Creator\" only when it is about AirHub or building skills/SOPs; "
    "\"Other\" only when it is clearly about none of them. Reply with strict JSON only: "
    '{"is_feedback": bool, "product": "RiaBiz"|"Ria"|"AirHub Creator"|"Other", '
    '"kind": "Idea"|"Bug"|"Complaint"|"Praise"|"Other", '
    '"summary": "one-line English summary"}'
)


@dataclass(frozen=True)
class Verdict:
    product: str
    kind: str
    summary: str


_PHONE_RE: Final[re.Pattern[str]] = re.compile(r"(?<![\w/.,-])\+?\(?\d[\d ()-]{6,20}\d(?![\w/,:])")
_DATE_RE: Final[re.Pattern[str]] = re.compile(r"\d{4}-\d{1,2}-\d{1,2}")
_PHONE_DIGITS: Final[range] = range(8, 16)
CONTACT_SUMMARY: Final[str] = "Left a contact number: follow up on WhatsApp"


def contact_verdict(message: str) -> Verdict | None:
    """A row for a number left for the team: on its own it is not feedback, but someone must call it."""
    for found in _PHONE_RE.findall(_DATE_RE.sub(" ", message or "")):
        if len(re.sub(r"\D", "", found)) in _PHONE_DIGITS:
            return Verdict(product="RiaBiz", kind="Other", summary=CONTACT_SUMMARY)
    return None


def _with_contact(feedback: Verdict | None, contact: Verdict | None) -> Verdict | None:
    """Feedback that carries a number keeps its kind, and its summary says a number was left."""
    if feedback is None or contact is None:
        return feedback or contact
    return replace(feedback, summary=f"{contact.summary} · {feedback.summary}"[:200])


def _parse_verdict(raw: str) -> Verdict | None:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("[feedback] classifier returned invalid JSON: %.120r", raw)
        return None
    if not isinstance(data, dict):
        logger.warning("[feedback] classifier JSON is not an object")
        return None
    if data.get("is_feedback") is not True:
        return None
    product, kind = data.get("product"), data.get("kind")
    summary = str(data.get("summary") or "").strip()
    if product not in PRODUCTS or kind not in KINDS or not summary:
        logger.warning("[feedback] classifier verdict rejected: %.200r", data)
        return None
    return Verdict(product=product, kind=kind, summary=summary[:200])


async def classify(
    client, model: str, user_message: str, recent_turns: Sequence[tuple[str, str]],
) -> Verdict | None:
    """Verdict when the message is product feedback, else None (never raises)."""
    context = "\n".join(f"{role}: {text}" for role, text in recent_turns[-_RECENT_TURNS:])
    prompt = f"Recent turns:\n{context}\n\nLatest user message:\n{user_message}"
    try:
        resp = await client.messages.create(
            model=model, max_tokens=_CLASSIFY_MAX_TOKENS, system=_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception:  # noqa: BLE001
        logger.warning("[feedback] classifier call failed", exc_info=True)
        return None
    raw = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    return _parse_verdict(raw)


def _notion_post(path: str, body: dict) -> dict:
    from src.notion_sync import _ncall
    return _ncall("POST", path, body)


def _text(value: str) -> list[dict]:
    return [{"text": {"content": value}}]


def _page_body(db_id: str, verdict: Verdict, message: str, sender: str, received_at: str) -> dict:
    return {
        "parent": {"database_id": db_id},
        "properties": {
            "Summary": {"title": _text(verdict.summary)},
            "Message": {"rich_text": _text(message[:MESSAGE_LIMIT])},
            "Product": {"select": {"name": verdict.product}},
            "Kind": {"select": {"name": verdict.kind}},
            "Status": {"select": {"name": "New"}},
            "Channel": {"select": {"name": CHANNEL_DM}},
            "Sender": {"rich_text": _text(sender)},
            "Received": {"date": {"start": received_at}},
        },
    }


async def record(db_id: str, verdict: Verdict, message: str, sender: str, received_at: str) -> None:
    """Create the Notion row (blocking HTTP runs off the event loop)."""
    body = _page_body(db_id, verdict, message, sender, received_at)
    await asyncio.to_thread(_notion_post, "/pages", body)


_tasks: set[asyncio.Task] = set()
_seen_ids: OrderedDict[str, None] = OrderedDict()


def _remember(message_id: str) -> bool:
    """True when this id is new (and now remembered); False for a retry."""
    if message_id in _seen_ids:
        return False
    _seen_ids[message_id] = None
    while len(_seen_ids) > _MAX_SEEN:
        _seen_ids.popitem(last=False)
    return True


async def _sender_label(config: FeedbackConfig, crm_key: str) -> str:
    """"@username (ig_<id>)" when Instagram tells us the handle, else the key."""
    if not (crm_key.startswith("ig_") and config.ig_account_id):
        return crm_key
    try:
        username = await meta_client.get_ig_username(
            crm_key[len("ig_"):], account_id=config.ig_account_id,
        )
    except Exception:  # noqa: BLE001
        logger.warning("[feedback] username lookup failed for %s", crm_key, exc_info=True)
        return crm_key
    return f"@{username} ({crm_key})" if username else crm_key


async def _capture(client, config, crm_key, user_message, recent_turns, received_at) -> None:
    try:
        verdict = _with_contact(
            await classify(client, config.model, user_message, recent_turns),
            contact_verdict(user_message),
        )
        if verdict is None:
            return
        sender = await _sender_label(config, crm_key)
        await dock_notify.notify(dock_notify.build_text(
            summary=verdict.summary, kind=verdict.kind, message=user_message, sender=sender,
        ))
        await record(config.notion_db_id, verdict, user_message, sender, received_at)
        logger.info("[feedback] recorded %s/%s from %s", verdict.product, verdict.kind, crm_key)
    except Exception:  # noqa: BLE001
        logger.exception("[feedback] capture failed for %s", crm_key)


def schedule_capture(
    client, config: FeedbackConfig, *, crm_key: str, user_message: str,
    recent_turns: Sequence[tuple[str, str]], message_id: str | None,
) -> None:
    """Fire-and-forget capture. Never raises, never blocks the caller."""
    try:
        if message_id and not _remember(message_id):
            return
        received_at = datetime.now(timezone.utc).isoformat()
        task = asyncio.create_task(
            _capture(client, config, crm_key, user_message, tuple(recent_turns), received_at)
        )
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception:  # noqa: BLE001
        logger.exception("[feedback] could not schedule capture for %s", crm_key)
