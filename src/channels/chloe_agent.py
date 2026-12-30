"""PersonaAgent — per-account IG+FB DM agents (separate route from Jessica pipeline).

Formerly ``ChloeAgent`` (renamed 2026-07 — one class serves every IP, not
just Chloe; ``ChloeAgent`` remains as a backwards-compat alias).

Each account runs its own persona JSON:
  - Chloe (陳芷晴)  — default, data/ips/chloe/persona.json
  - Jackie          — jackiechan.tcm, data/ips/jackie/persona.json

Features:
  * Greeting-first — every NEW conversation opens with the persona's intro bubbles.
  * Warm, educational, short replies (IG-DM cadence).
  * Stays on IG/FB — no WhatsApp push.
  * Reuses shared CRM (namespaced ig_<id>/fb_<id>) for conversation history.
  * One LLM call per turn.

Persona config: ``data/ips/chloe/persona.json`` (env override CHLOE_PERSONA_PATH).
Per-account persona: pass ``persona_path`` to the PersonaAgent constructor
(``src.ips.registry.get(ip_id).persona_path`` is the canonical source).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Mapping

from src.channels import content_ctas, conversation_digest
from src.ips.registry import FeedbackConfig
from src.crm.models import ConversationMessage

logger = logging.getLogger("channels.chloe")

_DEFAULT_PERSONA_PATH: Final[str] = str(
    Path(__file__).resolve().parent.parent.parent
    / "data" / "ips" / "chloe" / "persona.json"
)
_HISTORY_WINDOW: Final[int] = 16
_LANGUAGE_RULE: Final[str] = (
    "\n\n# Reply language (overrides every language instruction above)\n"
    "- This page is in {language}. Always reply in {language}, whatever language the person "
    "writes in and whatever language earlier messages used. Understand their message, but never "
    "switch language, even when asked: say in {language} that this page replies in {language}."
)


@dataclass(frozen=True)
class ChloePersona:
    """Immutable persona profile loaded from JSON (shared by Chloe + Jackie)."""

    display_name: str
    greeting_bubbles: tuple[str, ...]
    greeting_media_url: str
    system_prompt: str
    model: str
    max_tokens: int
    max_bubbles: int
    comment_ack: str = ""  # Public reply posted on the comment thread (catch-all)
    greetings_by_language: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ChloeReply:
    """Bubbles + optional media to send back on a DM."""

    bubbles: list[str] = field(default_factory=list)
    media: list[dict] = field(default_factory=list)  # [{url, after_bubble_idx}]
    failed: bool = False  # the model gave no answer, so the bubbles are only an apology


def _persona_path() -> Path:
    return Path(os.environ.get("CHLOE_PERSONA_PATH", _DEFAULT_PERSONA_PATH))


@lru_cache(maxsize=4)
def _load_persona(path_str: str, mtime: float) -> ChloePersona:
    data = json.loads(Path(path_str).read_text(encoding="utf-8"))
    return ChloePersona(
        display_name=str(data.get("display_name", "Chloe")),
        greeting_bubbles=tuple(str(b) for b in data.get("greeting_bubbles", []) if str(b).strip()),
        greeting_media_url=str(data.get("greeting_media_url", "")).strip(),
        system_prompt=str(data.get("system_prompt", "")),
        model=str(data.get("model", "gpt-4o-mini")),
        max_tokens=int(data.get("max_tokens", 400)),
        max_bubbles=int(data.get("max_bubbles", 3)),
        comment_ack=str(data.get("comment_ack", "")).strip(),
        greetings_by_language={
            str(lang): tuple(str(b) for b in bubbles if str(b).strip())
            for lang, bubbles in (data.get("greeting_bubbles_by_language") or {}).items()
        },
    )


def load_persona() -> ChloePersona:
    p = _persona_path()
    mtime = p.stat().st_mtime if p.exists() else 0.0
    return _load_persona(str(p), mtime)


class PersonaAgent:
    """Single-LLM-call social DM agent. Greeting-first, CRM-backed.

    One instance per IP/account — the persona JSON (constructor
    ``persona_path``, or the Chloe default) is the only thing that varies.
    """

    def __init__(
        self, client, crm, *, persona_path: str | None = None,
        feedback: FeedbackConfig | None = None, reply_language: str = "",
    ) -> None:
        # client: src.llm.LLMClient ; crm: CRM repo (same instance as pipeline)
        # persona_path: override the persona JSON (defaults to CHLOE_PERSONA_PATH env / chloe.json)
        self._client = client
        self._crm = crm
        self._persona_path = persona_path  # None → use global default
        self._consult = None  # consultation layer removed
        self._feedback = feedback  # None → this IP's conversations are not reported
        self._reply_language = reply_language  # "" → the persona decides

    def _persona(self) -> ChloePersona:
        """The active persona, fixed to this channel's language when it has one."""
        persona = self._base_persona()
        if not self._reply_language:
            return persona
        return replace(
            persona,
            greeting_bubbles=persona.greetings_by_language.get(
                self._reply_language, persona.greeting_bubbles),
            system_prompt=persona.system_prompt + _LANGUAGE_RULE.format(language=self._reply_language),
        )

    def _base_persona(self) -> ChloePersona:
        """Load and return the persona file (cached by mtime)."""
        if self._persona_path:
            p = Path(self._persona_path)
            mtime = p.stat().st_mtime if p.exists() else 0.0
            return _load_persona(self._persona_path, mtime)
        return load_persona()

    @property
    def comment_ack(self) -> str:
        """Public ack text to post on the comment thread (empty = no public ack)."""
        return self._persona().comment_ack

    async def respond(
        self, *, crm_key: str, user_message: str, message_id: str | None = None,
        content_state: dict[str, Any] | None = None,
    ) -> ChloeReply:
        """Produce Chloe's reply for one inbound DM.

        ``content_state`` (``content_ctas.state_for``) is set when this message asked for one
        piece of content. It is remembered, so later replies know about it too.

        Greeting-first: when the user has no prior conversation history,
        the persona greeting bubbles are sent first, then her answer.
        """
        persona = self._persona()

        # 1. Load user + decide if this is a first-touch conversation.
        # GREET ONCE PER USER: key the greeting off whether the user record
        # already exists — NOT off message history (which can read empty if
        # a persist hiccups, causing repeated greetings). get_or_create_user
        # always creates the row on the first turn, so an existing row means
        # we've met before.
        existing = await self._crm.get_user(crm_key)
        is_first_touch = existing is None
        user = existing if existing is not None else await self._crm.get_or_create_user(crm_key)
        history = list(getattr(user, "conversation_history", []) or [])
        logger.info(
            "[chloe] turn key=%s first_touch=%s history_len=%d existing=%s",
            crm_key, is_first_touch, len(history), existing is not None,
        )

        # 2. Decide whether we need the LLM. On a first-touch PURE greeting
        # (just "hi"/"你好"), the intro greeting IS the whole reply — no LLM
        # call, and no redundant second greeting. Otherwise generate an answer.
        # Booking intent short-circuits LLM — creates a video room immediately.
        need_llm = not (is_first_touch and _is_pure_greeting(user_message))
        answer_bubbles: list[str] = []
        failed = False
        if need_llm:
            try:
                turns = _count_user_turns(history)
                answer_bubbles = await self._generate(
                    persona, history, user_message, turns=turns,
                    follow_up=content_ctas.follow_up_from_state(
                        content_state or getattr(user, "temp_state", None)),
                )
            except Exception:  # noqa: BLE001
                logger.exception("[chloe] LLM generation failed for %s", crm_key)
                failed = True
                answer_bubbles = ["Sorry, I'm a little busy right now 🙏 Please try again in a moment 🌿"]

        # 3. Greeting-first composition.
        bubbles: list[str] = []
        media: list[dict] = []
        if is_first_touch:
            bubbles.extend(persona.greeting_bubbles)
            if persona.greeting_media_url:
                media.append({"url": persona.greeting_media_url,
                              "after_bubble_idx": max(0, len(persona.greeting_bubbles) - 1)})
        bubbles.extend(answer_bubbles)
        cap = len(persona.greeting_bubbles) + persona.max_bubbles
        bubbles = [b for b in bubbles if b.strip()][: max(1, cap)]

        # 4. Persist both sides to CRM (best-effort).
        await self._persist(crm_key, user_message, bubbles, message_id)
        if content_state:
            await self._remember_content(crm_key, content_state)

        return ChloeReply(bubbles=bubbles, media=media, failed=failed)

    async def _remember_content(self, crm_key: str, content_state: dict[str, Any]) -> None:
        try:
            user = await self._crm.get_or_create_user(crm_key)
            state = {**(getattr(user, "temp_state", None) or {}), **content_state}
            await self._crm.save_user(user.with_updates(temp_state=state))
        except Exception:
            logger.exception("[chloe] could not remember the content for %s", crm_key)

    async def _generate(
        self,
        persona: ChloePersona,
        history: list[ConversationMessage],
        user_message: str,
        *,
        turns: int = 0,
        follow_up: str = "",
    ) -> list[str]:
        messages: list[dict] = []
        for m in history[-_HISTORY_WINDOW:]:
            role = "user" if getattr(m, "role", "user") == "user" else "assistant"
            messages.append({"role": role, "content": getattr(m, "content", "")})
        messages.append({"role": "user", "content": user_message})
        system = persona.system_prompt
        if follow_up:
            system += (
                "\n\n# Why this person is here\nThey asked for something from one of our posts. "
                f"All the rules above still apply.\n{follow_up}"
            )
        resp = await self._client.messages.create(
            model=persona.model,
            max_tokens=persona.max_tokens,
            system=system,
            messages=messages,
        )
        text = "".join(
            block.text for block in resp.content if getattr(block, "type", "") == "text"
        )
        return _split_bubbles(text, persona.max_bubbles)

    async def _persist(
        self, crm_key: str, user_message: str, bubbles: list[str], message_id: str | None
    ) -> None:
        now = datetime.utcnow()
        try:
            await self._crm.append_message(
                crm_key,
                ConversationMessage(role="user", content=user_message, at=now,
                                    wa_message_id=message_id),
            )
            reply_text = "\n\n".join(bubbles)
            await self._crm.append_message(
                crm_key,
                ConversationMessage(role="chloe", content=reply_text, at=now),
            )
            if self._feedback is not None:
                await conversation_digest.mark_open(self._crm, self._feedback, crm_key, now)
        except Exception:  # noqa: BLE001
            logger.exception("[chloe] CRM persist failed for %s", crm_key)


# Backwards-compat alias — the class was named ChloeAgent until 2026-07.
ChloeAgent = PersonaAgent


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Whole-message greeting (no health content) → first-touch intro is enough.
_PURE_GREETING_RE = re.compile(
    r"^\s*(?:hi+|hey+|hello+|he+llo+|hihi|yo+|哈囉|哈罗|你好+|您好|早晨|早安|午安|晚安|"
    r"嗨+|喂+|hi 啊|hello 啊|在嗎|在吗|有人嗎|有人吗)\s*[!！~～.。、,，\s]*$",
    re.IGNORECASE,
)


def _is_pure_greeting(text: str) -> bool:
    """True when the whole message is just a greeting (no health content)."""
    return bool(_PURE_GREETING_RE.match((text or "").strip()))


def _count_user_turns(history: list[ConversationMessage]) -> int:
    """Number of user messages so far — the conversation 'depth'."""
    return sum(1 for m in history if getattr(m, "role", "") == "user")


def _split_bubbles(text: str, max_bubbles: int) -> list[str]:
    """Split Chloe's plain-text reply into bubbles on blank lines.

    Falls back to sentence-ish splitting if the model returned one blob.
    Always returns at least one bubble; caps at ``max_bubbles``.

    Overflow parts are MERGED into the final bubble, never dropped (bug fix
    2026-07-07 — a multi-point numbered-list answer past ``max_bubbles``
    was silently truncated in production, e.g. "1." sent then points
    2/3/4 lost entirely). Slicing with `[:max_bubbles]` used to just cut
    the tail off; now anything from `max_bubbles - 1` onward is folded
    into one last bubble instead.
    """
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(parts) <= 1:
        # single blob — split on newlines as a softer fallback
        parts = [p.strip() for p in text.split("\n") if p.strip()] or [text]
    if len(parts) <= max_bubbles:
        return parts
    keep = max(0, max_bubbles - 1)
    head = parts[:keep]
    tail = "\n\n".join(parts[keep:])
    return head + [tail]
