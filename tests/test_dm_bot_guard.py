"""Bot-loop guard on the DM path (incident 2026-12-11: two of our own IG
bots replied to each other every ~9 s)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.channels import bot_guard, comment_rules, meta_client, meta_webhook
from src.channels.meta_events import IncomingDM
from src.crm.models import ConversationMessage, User

RIA = "RIA_BIZ"
JACKIE = "JACKIE_BIZ"
T0 = datetime(2026, 12, 11, 10, 39, 0, tzinfo=timezone.utc)
BOT_TEXT = "你好呀！最近有咩身體不適想了解下？我哋可以幫你睇下，慢慢講都得。" * 2  # ~58 chars


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


class FakeCRM:
    def __init__(self):
        self.users: dict[str, User] = {}

    async def get_user(self, key, **_):
        return self.users.get(key)

    async def save_user(self, user):
        self.users[user.phone] = user

    def add_exchange(self, key, *, user_text, reply_at, role="chloe", user_at=None):
        u = self.users.get(key) or User(phone=key)
        hist = list(u.conversation_history)
        hist.append(ConversationMessage(role="user", content=user_text,
                                        at=_naive(user_at or reply_at - timedelta(seconds=1))))
        hist.append(ConversationMessage(role=role, content="reply", at=_naive(reply_at)))
        self.users[key] = u.with_updates(conversation_history=hist)


class Pipe:
    def __init__(self, crm):
        self._crm = crm
        self.calls = []

    async def run_turn(self, *, phone, user_message, **_):
        self.calls.append(user_message)
        raise AssertionError("pipeline must not be reached in these tests")


def dm(text, sender="BOT1", recipient=RIA):
    return IncomingDM(platform="instagram", sender_id=sender, recipient_id=recipient,
                      text=text, message_id="m", timestamp=0)


async def check(crm, d, at):
    return await bot_guard.should_mute(crm, d, now=at)


@pytest.mark.asyncio
async def test_incident_replay_mutes_on_second_signalled_turn():
    crm = FakeCRM()
    key = "ig_BOT1"
    crm.add_exchange(key, user_text="hi", reply_at=T0 - timedelta(seconds=60))
    # turn 1: 8 s after our reply, long -> signalled, still answered
    crm.add_exchange(key, user_text="hi", reply_at=T0)
    assert await check(crm, dm(BOT_TEXT), T0 + timedelta(seconds=8)) is False
    crm.add_exchange(key, user_text=BOT_TEXT, reply_at=T0 + timedelta(seconds=9))
    # turn 2: same text again, 8 s later -> muted
    assert await check(crm, dm(BOT_TEXT), T0 + timedelta(seconds=17)) is True
    # and stays muted on turn 3 without any further reply
    assert await check(crm, dm("anything"), T0 + timedelta(seconds=40)) is True


@pytest.mark.asyncio
async def test_speed_reason_logged(caplog):
    crm = FakeCRM()
    key = "ig_BOT1"
    crm.add_exchange(key, user_text="hi", reply_at=T0)
    await check(crm, dm("x" * 100), T0 + timedelta(seconds=5))
    crm.add_exchange(key, user_text="y" * 100, reply_at=T0 + timedelta(seconds=6))
    with caplog.at_level("WARNING"):
        assert await check(crm, dm("z" * 100), T0 + timedelta(seconds=12)) is True
    assert "[bot-guard] muted ig_BOT1 reason=speed" in caplog.text


@pytest.mark.asyncio
async def test_repeat_reason_logged(caplog):
    crm = FakeCRM()
    key = "ig_BOT1"
    crm.add_exchange(key, user_text="ok thanks", reply_at=T0)
    assert await check(crm, dm("ok thanks"), T0 + timedelta(seconds=25)) is False  # signal 1
    crm.add_exchange(key, user_text="ok thanks", reply_at=T0 + timedelta(seconds=26))
    with caplog.at_level("WARNING"):
        assert await check(crm, dm("ok thanks"), T0 + timedelta(seconds=50)) is True
    assert "reason=repeat" in caplog.text


@pytest.mark.asyncio
async def test_human_cases_never_muted():
    crm = FakeCRM()
    key = "ig_H1"
    # first turn, no history
    assert await check(crm, dm("x" * 200, sender="H1"), T0) is False
    crm.add_exchange(key, user_text="hello", reply_at=T0)
    t = T0
    for text, gap in [("ok", 3), ("yes", 2), ("好", 4), ("thanks!", 5)]:
        t = t + timedelta(seconds=gap)
        assert await check(crm, dm(text, sender="H1"), t) is False
        crm.add_exchange(key, user_text=text, reply_at=t + timedelta(seconds=1))
        t = t + timedelta(seconds=1)
    # slow typist: long text but 2 minutes later
    for i in range(4):
        t = t + timedelta(seconds=120)
        assert await check(crm, dm(f"my knees ache a lot lately, {i} " * 4, sender="H1"), t) is False
        crm.add_exchange(key, user_text="q", reply_at=t + timedelta(seconds=1))
    # one pasted long text 25 s after a reply (gap >= 20): fine
    assert await check(crm, dm("p" * 400, sender="H1"), t + timedelta(seconds=26)) is False


@pytest.mark.asyncio
async def test_human_one_long_paste_fast_is_single_signal_only():
    crm = FakeCRM()
    key = "ig_H2"
    crm.add_exchange(key, user_text="hello", reply_at=T0)
    assert await check(crm, dm("p" * 300, sender="H2"), T0 + timedelta(seconds=10)) is False
    crm.add_exchange(key, user_text="p" * 300, reply_at=T0 + timedelta(seconds=11))
    # a normal short follow-up resets the streak
    assert await check(crm, dm("thanks", sender="H2"), T0 + timedelta(seconds=40)) is False
    crm.add_exchange(key, user_text="thanks", reply_at=T0 + timedelta(seconds=41))
    assert await check(crm, dm("q" * 300, sender="H2"), T0 + timedelta(seconds=50)) is False


def _mute(crm, key, at, recipient=RIA):
    crm.add_exchange(key, user_text="seed", reply_at=at)
    return at


@pytest.mark.asyncio
async def test_mute_expires_after_24h():
    crm = FakeCRM()
    key = "ig_BOT1"
    crm.add_exchange(key, user_text="hi", reply_at=T0)
    await check(crm, dm("a" * 100), T0 + timedelta(seconds=5))
    crm.add_exchange(key, user_text="a" * 100, reply_at=T0 + timedelta(seconds=6))
    assert await check(crm, dm("b" * 100), T0 + timedelta(seconds=10)) is True
    assert await check(crm, dm("hello"), T0 + timedelta(hours=23)) is True
    assert await check(crm, dm("hello"), T0 + timedelta(hours=24, seconds=11)) is False


@pytest.mark.asyncio
async def test_mute_is_per_receiving_account():
    crm = FakeCRM()
    key = "ig_BOT1"
    crm.add_exchange(key, user_text="hi", reply_at=T0)
    await check(crm, dm("a" * 100, recipient=RIA), T0 + timedelta(seconds=5))
    crm.add_exchange(key, user_text="a" * 100, reply_at=T0 + timedelta(seconds=6))
    assert await check(crm, dm("b" * 100, recipient=RIA), T0 + timedelta(seconds=10)) is True
    # same person on another IP: not muted
    assert await check(crm, dm("hello", recipient=JACKIE), T0 + timedelta(seconds=300)) is False


@pytest.mark.asyncio
async def test_mute_persists_across_fresh_instance_and_guard_state():
    crm = FakeCRM()
    key = "ig_BOT1"
    crm.add_exchange(key, user_text="hi", reply_at=T0)
    await check(crm, dm("a" * 100), T0 + timedelta(seconds=5))
    crm.add_exchange(key, user_text="a" * 100, reply_at=T0 + timedelta(seconds=6))
    await check(crm, dm("b" * 100), T0 + timedelta(seconds=10))
    # "restart": brand new objects reading only the CRM record
    fresh_crm = FakeCRM()
    fresh_crm.users = dict(crm.users)
    assert await bot_guard.should_mute(fresh_crm, dm("hi"), now=T0 + timedelta(minutes=5)) is True


@pytest.mark.asyncio
async def test_guard_fails_open_on_crm_error():
    class Boom:
        async def get_user(self, *a, **k):
            raise RuntimeError("db down")

    assert await bot_guard.should_mute(Boom(), dm("a" * 100), now=T0) is False
    assert await bot_guard.should_mute(None, dm("a" * 100), now=T0) is False


@pytest.mark.asyncio
async def test_dispatch_skips_agent_and_send_when_muted(monkeypatch):
    sent = []

    async def fake_send_dm(rid, text, **kw):
        sent.append(text)
        class R: ok = True
        return R()

    monkeypatch.setattr(meta_client, "send_dm", fake_send_dm)
    monkeypatch.setattr(comment_rules, "match", lambda *a, **k: None)
    monkeypatch.setattr(meta_webhook, "_social_pipeline_accounts", lambda: set())

    class Agent:
        calls = 0
        async def respond(self, **_):
            Agent.calls += 1
            raise AssertionError("agent must not run for a muted sender")

    monkeypatch.setattr(meta_webhook, "_get_agent", lambda rid: Agent())
    crm = FakeCRM()
    key = "ig_BOT1"
    now = datetime.now(timezone.utc)
    crm.add_exchange(key, user_text="hi", reply_at=now - timedelta(seconds=1))
    # pre-mute via two signalled checks
    await bot_guard.should_mute(crm, dm("a" * 100), now=now + timedelta(seconds=5))
    crm.add_exchange(key, user_text="a" * 100, reply_at=now + timedelta(seconds=6))
    await bot_guard.should_mute(crm, dm("b" * 100), now=now + timedelta(seconds=10))
    pipe = Pipe(crm)
    await meta_webhook._dispatch_dm(dm("hello again"), pipe)
    assert Agent.calls == 0
    assert sent == []
