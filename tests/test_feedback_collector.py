"""Feedback collector: classify, record to Notion, schedule fire-and-forget."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.channels import feedback_collector as fc
from src.channels.chloe_agent import PersonaAgent
from src.ips import registry

DB = "433f2a3f-4320-81db-aa9c-d0e427b23336"


class _Msgs:
    def __init__(self, text):
        self.text, self.calls = text, []

    async def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text)])


class _Client:
    def __init__(self, text="ok"):
        self.messages = _Msgs(text)


GOOD = json.dumps({"is_feedback": True, "product": "Ria", "kind": "Idea",
                   "summary": "Wants dark mode"})


@pytest.mark.asyncio
async def test_classify_valid_json_returns_verdict():
    v = await fc.classify(_Client(GOOD), "gpt-4o-mini", "add dark mode pls", [])
    assert v == fc.Verdict(product="Ria", kind="Idea", summary="Wants dark mode")


@pytest.mark.asyncio
async def test_classify_tolerates_code_fence():
    v = await fc.classify(_Client(f"```json\n{GOOD}\n```"), "m", "x", [])
    assert v is not None and v.kind == "Idea"


@pytest.mark.asyncio
async def test_classify_not_feedback_is_none():
    raw = json.dumps({"is_feedback": False, "product": "Other", "kind": "Other", "summary": ""})
    assert await fc.classify(_Client(raw), "m", "how much?", []) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "not json at all",
    json.dumps({"is_feedback": True, "product": "Nope", "kind": "Idea", "summary": "s"}),
    json.dumps({"is_feedback": True, "product": "Ria", "kind": "Rant", "summary": "s"}),
    json.dumps({"is_feedback": True, "product": "Ria", "kind": "Bug", "summary": " "}),
    "[1,2]",
])
async def test_classify_garbage_is_none(raw):
    assert await fc.classify(_Client(raw), "m", "x", []) is None


@pytest.mark.asyncio
async def test_classify_llm_error_is_none():
    class Boom:
        class messages:
            @staticmethod
            async def create(**_):
                raise RuntimeError("down")
    assert await fc.classify(Boom(), "m", "x", []) is None


@pytest.mark.asyncio
async def test_classify_passes_model_and_roomy_max_tokens():
    c = _Client(GOOD)
    await fc.classify(c, "gpt-4o-mini", "x", [("user", "a"), ("assistant", "b")])
    call = c.messages.calls[0]
    assert call["model"] == "gpt-4o-mini" and call["max_tokens"] >= 300


@pytest.mark.asyncio
async def test_record_posts_exact_payload(monkeypatch):
    sent = []
    monkeypatch.setattr(fc, "_notion_post", lambda path, body: sent.append((path, body)) or {})
    v = fc.Verdict("AirHub Creator", "Bug", "Export fails")
    await fc.record(DB, v, "m" * 2500, "ig_42", "2026-12-11T01:02:03+00:00")
    path, body = sent[0]
    assert path == "/pages"
    assert body["parent"] == {"database_id": DB}
    p = body["properties"]
    assert p["Summary"] == {"title": [{"text": {"content": "Export fails"}}]}
    assert p["Product"] == {"select": {"name": "AirHub Creator"}}
    assert p["Kind"] == {"select": {"name": "Bug"}}
    assert p["Status"] == {"select": {"name": "New"}}
    assert p["Channel"] == {"select": {"name": "Instagram DM"}}
    assert p["Sender"] == {"rich_text": [{"text": {"content": "ig_42"}}]}
    assert p["Received"] == {"date": {"start": "2026-12-11T01:02:03+00:00"}}
    assert len(p["Message"]["rich_text"][0]["text"]["content"]) == 1900


# --- schedule_capture -------------------------------------------------------

RIA_IG = "17841450970892002"
CFG = fc.FeedbackConfig(notion_db_id=DB, model="gpt-4o-mini", ig_account_id=RIA_IG)


@pytest.fixture(autouse=True)
def _reset():
    fc._seen_ids.clear()
    yield
    fc._seen_ids.clear()


async def _drain():
    while fc._tasks:
        await asyncio.gather(*list(fc._tasks), return_exceptions=True)


@pytest.mark.asyncio
async def test_schedule_capture_classifies_then_records(monkeypatch):
    rec = []

    async def fake_record(*a, **k):
        rec.append((a, k))
    monkeypatch.setattr(fc, "record", fake_record)
    fc.schedule_capture(_Client(GOOD), CFG, crm_key="ig_1", user_message="hey",
                        recent_turns=[], message_id="m1")
    await _drain()
    assert len(rec) == 1 and rec[0][0][0] == DB


@pytest.mark.asyncio
async def test_schedule_capture_never_raises_and_logs(monkeypatch, caplog):
    async def boom(*a, **k):
        raise RuntimeError("notion down")
    monkeypatch.setattr(fc, "record", boom)
    fc.schedule_capture(_Client(GOOD), CFG, crm_key="ig_1", user_message="hey",
                        recent_turns=[], message_id="m2")
    await _drain()
    assert "ig_1" in caplog.text


@pytest.mark.asyncio
async def test_schedule_capture_dedupes_message_id(monkeypatch):
    n = []

    async def fake_record(*a, **k):
        n.append(1)
    monkeypatch.setattr(fc, "record", fake_record)
    for _ in range(3):
        fc.schedule_capture(_Client(GOOD), CFG, crm_key="ig_1", user_message="hey",
                            recent_turns=[], message_id="same")
    await _drain()
    assert len(n) == 1


@pytest.mark.asyncio
async def test_seen_ids_bounded():
    for i in range(fc._MAX_SEEN + 50):
        fc._remember(f"id{i}")
    assert len(fc._seen_ids) == fc._MAX_SEEN


@pytest.mark.asyncio
async def test_task_refs_released_when_done(monkeypatch):
    async def fake_record(*a, **k):
        return None
    monkeypatch.setattr(fc, "record", fake_record)
    fc.schedule_capture(_Client(GOOD), CFG, crm_key="k", user_message="x",
                        recent_turns=[], message_id=None)
    assert len(fc._tasks) == 1
    await _drain()
    await asyncio.sleep(0)
    assert not fc._tasks


# --- registry ---------------------------------------------------------------

def test_registry_exposes_feedback_for_ria_only():
    ria = registry.get("ria")
    assert ria.feedback == CFG
    others = [ip for ip in registry.all_ips() if ip.id != "ria"]
    assert others and all(ip.feedback is None for ip in others)


# --- PersonaAgent hook ------------------------------------------------------

class _User:
    def __init__(self, h):
        self.conversation_history = h


class _CRM:
    def __init__(self, existing=False):
        self.existing = existing

    async def get_user(self, key, **_):
        return _User([]) if self.existing else None

    async def get_or_create_user(self, key):
        return _User([])

    async def append_message(self, key, msg):
        pass


@pytest.fixture
def calls(monkeypatch):
    out = []
    from src.channels import chloe_agent
    monkeypatch.setattr(chloe_agent.feedback_collector, "schedule_capture",
                        lambda *a, **k: out.append(k))
    return out


@pytest.mark.asyncio
async def test_agent_schedules_capture_with_user_text(calls):
    agent = PersonaAgent(client=_Client("thanks!"), crm=_CRM(True), feedback=CFG)
    await agent.respond(crm_key="ig_9", user_message="love it", message_id="m9")
    assert len(calls) == 1
    assert calls[0]["user_message"] == "love it" and calls[0]["crm_key"] == "ig_9"
    assert calls[0]["message_id"] == "m9"


@pytest.mark.asyncio
async def test_agent_without_config_schedules_nothing(calls):
    agent = PersonaAgent(client=_Client("x"), crm=_CRM(True))
    await agent.respond(crm_key="ig_9", user_message="love it", message_id="m9")
    assert calls == []


@pytest.mark.asyncio
async def test_agent_first_touch_greeting_skips_capture(calls):
    agent = PersonaAgent(client=_Client("x"), crm=_CRM(False), feedback=CFG)
    await agent.respond(crm_key="ig_9", user_message="hi", message_id="m1")
    assert calls == []


@pytest.mark.asyncio
async def test_agent_reply_unaffected_by_scheduler_raising(monkeypatch):
    from src.channels import chloe_agent

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(chloe_agent.feedback_collector, "schedule_capture", boom)
    agent = PersonaAgent(client=_Client("thanks!"), crm=_CRM(True), feedback=CFG)
    reply = await agent.respond(crm_key="k", user_message="nice", message_id="m")
    assert reply.bubbles == ["thanks!"]


@pytest.mark.asyncio
async def test_agent_reply_not_delayed_by_hanging_capture(monkeypatch):
    never = asyncio.Event()

    async def hang(*a, **k):
        await never.wait()
    monkeypatch.setattr(fc, "record", hang)
    fc._seen_ids.clear()
    agent = PersonaAgent(client=_Client(GOOD), crm=_CRM(True), feedback=CFG)
    reply = await asyncio.wait_for(
        agent.respond(crm_key="k", user_message="nice", message_id="hang1"), 2)
    assert reply.bubbles
    for t in list(fc._tasks):
        t.cancel()
    await asyncio.gather(*list(fc._tasks), return_exceptions=True)


# --- sender username --------------------------------------------------------

def _capture_with_lookup(monkeypatch, client, lookup):
    rec, asked = [], []

    async def fake_record(db_id, verdict, message, sender, received_at):
        rec.append(sender)

    async def fake_lookup(igsid, *, account_id):
        asked.append((igsid, account_id))
        return await lookup()
    monkeypatch.setattr(fc, "record", fake_record)
    monkeypatch.setattr(fc.meta_client, "get_ig_username", fake_lookup)
    fc.schedule_capture(client, CFG, crm_key="ig_555", user_message="nice",
                        recent_turns=[], message_id=None)
    return rec, asked


@pytest.mark.asyncio
async def test_sender_shows_username_and_id(monkeypatch):
    async def found():
        return "shiv"
    rec, asked = _capture_with_lookup(monkeypatch, _Client(GOOD), found)
    await _drain()
    assert asked == [("555", RIA_IG)]
    assert rec == ["@shiv (ig_555)"]


@pytest.mark.asyncio
async def test_sender_falls_back_to_id_when_lookup_empty(monkeypatch):
    async def empty():
        return ""
    rec, _ = _capture_with_lookup(monkeypatch, _Client(GOOD), empty)
    await _drain()
    assert rec == ["ig_555"]


@pytest.mark.asyncio
async def test_sender_falls_back_to_id_when_lookup_raises(monkeypatch):
    async def boom():
        raise RuntimeError("graph down")
    rec, _ = _capture_with_lookup(monkeypatch, _Client(GOOD), boom)
    await _drain()
    assert rec == ["ig_555"]


@pytest.mark.asyncio
async def test_no_lookup_when_not_feedback(monkeypatch):
    async def found():
        return "shiv"
    not_fb = json.dumps({"is_feedback": False, "product": "Ria", "kind": "Other", "summary": "q"})
    rec, asked = _capture_with_lookup(monkeypatch, _Client(not_fb), found)
    await _drain()
    assert rec == [] and asked == []


@pytest.mark.asyncio
async def test_no_lookup_for_non_instagram_key(monkeypatch):
    rec, asked = [], []

    async def fake_record(db_id, verdict, message, sender, received_at):
        rec.append(sender)

    async def fake_lookup(igsid, *, account_id):
        asked.append(igsid)
        return "x"
    monkeypatch.setattr(fc, "record", fake_record)
    monkeypatch.setattr(fc.meta_client, "get_ig_username", fake_lookup)
    fc.schedule_capture(_Client(GOOD), CFG, crm_key="fb_9", user_message="nice",
                        recent_turns=[], message_id=None)
    await _drain()
    assert rec == ["fb_9"] and asked == []


def test_riabiz_feedback_is_accepted_and_is_the_default_product():
    raw = json.dumps({"is_feedback": True, "product": "RiaBiz", "kind": "Idea", "summary": "Wants Malay pages"})
    assert fc._parse_verdict(raw) == fc.Verdict(product="RiaBiz", kind="Idea", summary="Wants Malay pages")
    assert "unnamed = RiaBiz" in fc._SYSTEM


@pytest.mark.parametrize("text", ["+852 9123 4567", "my whatsapp is 60123456789", "012-345 6789 thanks", "91234567"])
def test_a_left_phone_number_becomes_a_contact_row(text):
    verdict = fc.contact_verdict(text)
    assert verdict is not None and verdict.product == "RiaBiz" and verdict.kind == "Other"


@pytest.mark.parametrize("text", ["open 2026-12-23", "HKD 280", "we have 1200 customers", "10:00-18:00", "hello", "budget is 1,500,000",
                                  "https://example.com/p/1234567890"])
def test_ordinary_numbers_are_not_contacts(text):
    assert fc.contact_verdict(text) is None


@pytest.mark.asyncio
async def test_a_bare_number_is_recorded_even_when_not_feedback(monkeypatch):
    rows = []

    async def no_feedback(*_a, **_k):
        return None

    async def label(*_a, **_k):
        return "@owner"

    async def record(_db, verdict, message, sender, _at):
        rows.append((verdict.summary, message, sender))

    monkeypatch.setattr(fc, "classify", no_feedback)
    monkeypatch.setattr(fc, "_sender_label", label)
    monkeypatch.setattr(fc, "record", record)
    config = type("C", (), {"model": "m", "notion_db_id": "db", "ig_account_id": "1"})()
    await fc._capture(None, config, "ig_1", "+852 9123 4567", (), "2026-12-23T00:00:00Z")
    assert rows == [("Left a contact number: follow up on WhatsApp", "+852 9123 4567", "@owner")]


def test_feedback_with_a_number_keeps_its_kind_and_flags_the_number():
    feedback = fc.Verdict("RiaBiz", "Bug", "Page is blank")
    both = fc._with_contact(feedback, fc.contact_verdict("+852 9123 4567"))
    assert both.kind == "Bug" and both.summary == f"{fc.CONTACT_SUMMARY} · Page is blank"
    assert fc._with_contact(feedback, None) == feedback and fc._with_contact(None, None) is None
