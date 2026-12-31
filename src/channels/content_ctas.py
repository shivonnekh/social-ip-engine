"""Per-content keyword replies: ``data/ips/<ip>/content_ctas.json``.

One entry is one piece of content. Each language has its own keywords and its own reply,
served only on that IP's accounts in that language::

    [{
      "id": "menu-tips",                       unique name, used in logs and to avoid repeats
      "replies": {
        "en": {
          "keywords": ["menu"],                what people comment or DM
          "posts": ["1789..."],                optional: only comments under these posts. Instagram
                                               media id, or Facebook post id (not the video id)
          "caption_match": "spring menu",      optional: only comments under a post whose caption
                                               contains this (case and spacing do not matter).
                                               With "posts" too, either one is enough
          "whole_comment": true,               optional: the keyword must be the whole comment,
                                               apart from punctuation, spaces and emoji. For
                                               answers such as YES and NO
          "mode": "fixed",                     "fixed" sends dm_text, "ai": the account's AI answers
          "dm_text": "Here is the guide...",   required for "fixed", at most 1000 bytes
                                               (about 330 Chinese characters)
          "image_urls": [],                    optional, "fixed" only
          "public_ack": "Check your DM!",      optional reply under the comment
          "follow_up": "They asked for..."     what the AI should know in the chat afterwards;
        }                                      required for "ai"
      }
    }]

These come before the general rules in ``data/channels/comment_responses.json``. That file is
written by notion-sync, so hand-written content lives here instead. A broken entry is logged and
skipped, and never takes the others down.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.ips import registry as ip_registry

logger = logging.getLogger(__name__)

FILENAME = "content_ctas.json"
_MODES = ("fixed", "ai")
MAX_TEXT_BYTES = 1000  # Instagram rejects a longer message
_STATE_KEY = "content_cta"
_ENTRY_KEYS = frozenset({"id", "replies"})
_REPLY_KEYS = frozenset(
    {"keywords", "posts", "caption_match", "whole_comment", "mode", "dm_text", "image_urls", "public_ack",
     "follow_up"})


@dataclass(frozen=True)
class ContentReply:
    content_id: str
    language: str
    accounts: tuple[str, ...]
    keywords: tuple[str, ...]
    posts: tuple[str, ...]
    use_ai: bool
    dm_text: str
    image_urls: tuple[str, ...]
    public_ack: str
    follow_up: str
    caption_match: str = ""  # normalised
    whole_comment: bool = False


def normalise(text: str) -> str:
    """How captions are compared: same width, same case, single spaces."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _accounts_by_language(ip: ip_registry.IPRecord) -> dict[str, tuple[str, ...]]:
    ids = [c.account_id for c in ip.channels.values() if c.account_id]
    languages = {i: ip_registry.account_language(i, (ip,)) for i in ids}
    return {lang: tuple(i for i in ids if languages[i] == lang) for lang in languages.values()}


def _text(spec: dict[str, Any], key: str) -> str:
    value = spec.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"'{key}' must be text")
    return value.strip()


def _texts(spec: dict[str, Any], key: str) -> tuple[str, ...]:
    value = spec.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"'{key}' must be a list of text")
    return tuple(v.strip() for v in value)


def _reject_unknown(spec: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(spec) - allowed)
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")


def _parse_reply(
    content_id: str, language: str, spec: object, accounts: dict[str, tuple[str, ...]],
) -> ContentReply:
    if not isinstance(spec, dict):
        raise ValueError("must be an object")
    _reject_unknown(spec, _REPLY_KEYS)
    if language not in accounts:
        raise ValueError(f"no account in this language (have: {', '.join(sorted(accounts))})")
    mode = spec.get("mode", "fixed")
    if mode not in _MODES:
        raise ValueError(f"'mode' must be one of {', '.join(_MODES)}")
    whole_comment = spec.get("whole_comment", False)
    if not isinstance(whole_comment, bool):
        raise ValueError("'whole_comment' must be true or false")
    reply = ContentReply(
        content_id=content_id, language=language, accounts=accounts[language],
        keywords=tuple(k.lower() for k in _texts(spec, "keywords")), posts=_texts(spec, "posts"),
        use_ai=mode == "ai", dm_text=_text(spec, "dm_text"), image_urls=_texts(spec, "image_urls"),
        public_ack=_text(spec, "public_ack"), follow_up=_text(spec, "follow_up"),
        caption_match=normalise(_text(spec, "caption_match")), whole_comment=whole_comment,
    )
    if "caption_match" in spec and not reply.caption_match:
        raise ValueError("'caption_match' is empty")
    if not reply.keywords:
        raise ValueError("'keywords' is empty")
    if reply.use_ai and not reply.follow_up:
        raise ValueError("'ai' needs 'follow_up'")
    if reply.use_ai and (reply.dm_text or reply.image_urls):
        raise ValueError("'ai' writes its own reply, so 'dm_text' and 'image_urls' must be empty")
    if not reply.use_ai and not reply.dm_text:
        raise ValueError("'fixed' needs 'dm_text'")
    size = len(reply.dm_text.encode("utf-8"))
    if size > MAX_TEXT_BYTES:
        raise ValueError(f"'dm_text' is too long ({size} bytes, at most {MAX_TEXT_BYTES})")
    return reply


def _clashes(reply: ContentReply, others: list[ContentReply]) -> str:
    """A keyword already taken for the same language and place would never fire."""
    for other in others:
        anywhere = not (reply.posts or reply.caption_match or other.posts or other.caption_match)
        same_caption = reply.caption_match and reply.caption_match == other.caption_match
        same_place = anywhere or same_caption or set(reply.posts) & set(other.posts)
        shared = set(reply.keywords) & set(other.keywords)
        if reply.language == other.language and same_place and shared:
            return f"keyword {sorted(shared)[0]!r} is already used by '{other.content_id}'"
    return ""


def parse(data: object, ip: ip_registry.IPRecord) -> tuple[tuple[ContentReply, ...], list[str]]:
    """Every usable reply, plus a plain-English problem for each one left out."""
    if not isinstance(data, list):
        return (), ["the file must be a list"]
    accounts = _accounts_by_language(ip)
    replies: list[ContentReply] = []
    problems: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(data):
        name = f"entry {index + 1}"
        try:
            if not isinstance(entry, dict):
                raise ValueError("must be an object")
            content_id = _text(entry, "id")
            if not content_id:
                raise ValueError("'id' is missing")
            name = content_id
            _reject_unknown(entry, _ENTRY_KEYS)
            if content_id in seen:
                raise ValueError("'id' is used twice")
            seen.add(content_id)
            by_language = entry.get("replies")
            if not isinstance(by_language, dict) or not by_language:
                raise ValueError("'replies' is missing")
        except ValueError as exc:
            problems.append(f"{name}: {exc}")
            continue
        for language, spec in by_language.items():
            try:
                reply = _parse_reply(content_id, language, spec, accounts)
                clash = _clashes(reply, replies)
                if clash:
                    raise ValueError(clash)
                replies.append(reply)
            except ValueError as exc:
                problems.append(f"{name} ({language}): {exc}")
    return tuple(replies), problems


@lru_cache(maxsize=16)
def _load_file(path: Path, mtime: float, ip_id: str) -> tuple[ContentReply, ...]:
    """Cached on the modified time, so an edit is picked up without a restart."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("[content_ctas] cannot read %s: %s", path, exc)
        return ()
    replies, problems = parse(data, ip_registry.get(ip_id))
    for problem in problems:
        logger.error("[content_ctas] skipped in %s: %s", path, problem)
    return replies


def load() -> tuple[ContentReply, ...]:
    found: list[ContentReply] = []
    for ip in ip_registry.all_ips():
        path = ip.root_dir / FILENAME
        if path.exists():
            found.extend(_load_file(path, path.stat().st_mtime, ip.id))
    return tuple(found)


def state_for(content_id: str, account_id: str) -> dict[str, dict[str, str]]:
    """The ``temp_state`` entry that remembers which content a person came from."""
    return {_STATE_KEY: {"id": content_id, "account": account_id}}


def join_to_fit(bubbles: list[str]) -> str:
    """One message, because a comment allows a single private reply. The answer comes last, so
    the greeting is what gets dropped when it is too long."""
    while len(bubbles) > 1 and len("\n\n".join(bubbles).encode("utf-8")) > MAX_TEXT_BYTES:
        bubbles = bubbles[1:]
    return "\n\n".join(bubbles)


def follow_up_from_state(temp_state: dict[str, Any] | None) -> str:
    """The follow-up for the content this person came from, or ""."""
    saved = (temp_state or {}).get(_STATE_KEY)
    if not isinstance(saved, dict):
        return ""
    return follow_up_for(str(saved.get("id", "")), str(saved.get("account", "")))


def follow_up_for(content_id: str, account_id: str) -> str:
    """What the AI should know about this content, or "" once it has been removed."""
    canonical = ip_registry.canonical_account_id(account_id)
    return next((r.follow_up for r in load()
                 if r.content_id == content_id and canonical in r.accounts), "")
