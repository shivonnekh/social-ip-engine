"""Tell the team's Dock group that an Instagram DM needs a person.

Off until ``DOCK_NOTIFY_WEBHOOK`` holds the group's incoming webhook URL. That
URL is a secret: it is never logged (see ``web._RedactTokens``), nor is any
exception text, because httpx puts the URL in its messages.
"""

from __future__ import annotations

import logging
import os
from typing import Final

import httpx

logger = logging.getLogger("channels.dock_notify")

WEBHOOK_ENV: Final[str] = "DOCK_NOTIFY_WEBHOOK"
_HOOK_PREFIX: Final[str] = "https://dock.bobwork.ai/"
_MESSAGE_LIMIT: Final[int] = 500
_TIMEOUT_S: Final[float] = 10.0


def _inert(text: str) -> str:
    """Customer text must not tag anyone in the group."""
    return text.replace("@", "@\u200b")


def build_text(*, summary: str, kind: str, message: str, sender: str) -> str:
    quoted = message.strip()
    if len(quoted) > _MESSAGE_LIMIT:
        quoted = quoted[:_MESSAGE_LIMIT] + "…"
    return "\n".join((
        f"New RiaBiz message on Instagram ({kind})",
        f"From: {_inert(sender)}",
        f"Summary: {_inert(summary)}",
        f"They wrote: {_inert(quoted)}",
        "All messages: https://airhub.ria.com.ai/feedback",
    ))


async def notify(text: str) -> bool:
    """True when Dock took the message. Never raises."""
    url = os.environ.get(WEBHOOK_ENV, "").strip()
    if not url:
        return False
    if not url.startswith(_HOOK_PREFIX):
        logger.error("[dock] %s is not a Dock webhook; nothing sent", WEBHOOK_ENV)
        return False
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
            resp = await client.post(url, json={"msg_type": "text", "content": {"text": text}})
        code = resp.json().get("code", 0) if resp.status_code == 200 else None
    except Exception as exc:  # noqa: BLE001
        logger.error("[dock] notify failed: %s", type(exc).__name__)
        return False
    if code != 0:
        logger.error("[dock] notify refused: http=%s code=%s", resp.status_code, code)
        return False
    return True
