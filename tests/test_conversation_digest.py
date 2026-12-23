"""One report per conversation: timing, restarts, failures, phone numbers. Uses the real SQLite repo."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from src.channels import conversation_digest as cd
from src.channels.chloe_agent import PersonaAgent
from src.crm.models import ConversationMessage
from src.crm.repo import CRMRepo
from src.ips import registry
from src.ips.registry import FeedbackConfig

CFG = FeedbackConfig(notion_db_id="db", model="m", ig_account_id="ria")
T0 = datetime(2026, 12, 23, 4, 0, 0, 5)
MIN = timedelta(minutes=1)
GOOD = {"worth_reporting": True, "headline": "Wants to list a salon", "about": "Runs a salon", "points": ["Asked how to list"],
        "next_step": "Help them list", "kind": "Question"}


class Model:
    def __init__(self, answer=GOOD, during=None):
        self.answer, self.during, self.prompts = answer, during, []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kw):
        self.prompts.append(kw["messages"][0]["content"])
        if self.during:
            await self.during()
        if isinstance(self.answer, Exception):
            raise self.answer
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])


@pytest_asyncio.fixture
async def crm(tmp_path):
    repo = await CRMRepo.connect(tmp_path / "t.db")
    yield repo
    await repo.close()


@pytest.fixture
def rows(monkeypatch):
    saved = []

    async def record(_db, digest, body, sender, received_at):
        saved.append(SimpleNamespace(digest=digest, body=body, sender=sender, received=received_at))
        return "https://notion.so/row"

    async def username(igsid, *, account_id):
        return "owner"

    monkeypatch.setattr(cd, "record", record)
    monkeypatch.setattr(cd.meta_client, "get_ig_username", username)
    return saved


async def say(crm, text, at, key="ig_1", cfg=CFG):
    await crm.get_or_create_user(key)
    await crm.append_message(key, ConversationMessage(role="user", content=text, at=at))
    await crm.append_message(key, ConversationMessage(role="chloe", content="reply", at=at))
    await cd.mark_open(crm, cfg, key, at)


@pytest.mark.asyncio
async def test_twenty_turns_make_one_report_after_the_quiet_time(crm, rows):
    model = Model()
    for i in range(20):
        await say(crm, f"message {i}", T0 + i * MIN)
        await cd.run_once(model, crm, CFG, now=T0 + i * MIN + timedelta(seconds=30))
    last = T0 + 19 * MIN
    await cd.run_once(model, crm, CFG, now=last + cd.QUIET - timedelta(seconds=1))
    assert rows == [] and model.prompts == []
    for later in (0, 1, 90):
        await cd.run_once(model, crm, CFG, now=last + cd.QUIET + later * MIN)
    assert len(rows) == 1 and len(model.prompts) == 1
    assert model.prompts[0].endswith("every field in English, translating where needed.")
    assert "message 0" in model.prompts[0] and "message 19" in model.prompts[0]
    assert "Chat: 20 messages from them" in rows[0].body and rows[0].sender == "@owner (ig_1)"
    assert rows[0].received == "2026-12-23T04:00:00.000005+00:00"


@pytest.mark.asyncio
async def test_two_people_get_two_reports_and_other_accounts_none(crm, rows):
    await say(crm, "a", T0, key="ig_1")
    await say(crm, "b", T0, key="ig_2")
    await say(crm, "c", T0, key="ig_3", cfg=FeedbackConfig("db", "m", "someone-else"))
    await cd.run_once(Model(), crm, CFG, now=T0 + 20 * MIN)
    assert sorted(r.sender for r in rows) == ["@owner (ig_1)", "@owner (ig_2)"]


@pytest.mark.asyncio
async def test_coming_back_later_is_a_new_report_with_only_the_new_part(crm, rows):
    model = Model()
    await say(crm, "first visit", T0)
    await cd.run_once(model, crm, CFG, now=T0 + 20 * MIN)
    await say(crm, "second visit", T0 + 60 * MIN)
    await cd.run_once(model, crm, CFG, now=T0 + 80 * MIN)
    assert len(rows) == 2 and "first visit" not in rows[1].body and "has written before" in rows[1].body
    assert "context only" in model.prompts[1] and "first visit" in model.prompts[1]


@pytest.mark.asyncio
async def test_a_message_sent_while_we_summarise_is_not_lost(crm, rows):
    late = T0 + 20 * MIN

    async def they_write_again():
        model.during = None
        await say(crm, "one more thing", late)

    model = Model(during=they_write_again)
    await say(crm, "hello, how do I list?", T0)
    await cd.run_once(model, crm, CFG, now=late)
    await cd.run_once(model, crm, CFG, now=late + 20 * MIN)
    assert len(rows) == 2 and "one more thing" in rows[1].body and "how do I list" not in rows[1].body


@pytest.mark.asyncio
async def test_small_talk_is_not_reported_but_a_number_always_is(crm, rows):
    chatter = Model({"worth_reporting": False, "headline": ""})
    await say(crm, "ok", T0, key="ig_1")
    await say(crm, "+852 9123 4567", T0, key="ig_2")
    await cd.run_once(chatter, crm, CFG, now=T0 + 20 * MIN)
    assert len(rows) == 1 and "WhatsApp: +85291234567" in rows[0].body and rows[0].digest.headline
    assert await crm.list_open_conversations("ria") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [RuntimeError("down"), "not json", {"headline": "x"}])
async def test_a_failing_model_is_retried_then_the_chat_is_sent_unsummarised(crm, rows, bad):
    await say(crm, "my page is broken", T0)
    await cd.run_once(Model(bad), crm, CFG, now=T0 + 20 * MIN)
    assert rows == [] and len(await crm.list_open_conversations("ria")) == 1
    await cd.run_once(Model(bad), crm, CFG, now=T0 + 61 * MIN)
    assert len(rows) == 1 and "my page is broken" in rows[0].body


@pytest.mark.asyncio
async def test_a_notion_failure_is_retried(crm, rows, monkeypatch):
    good_record = cd.record

    async def down(*_a):
        raise RuntimeError("notion down")

    await say(crm, "hi, price?", T0)
    monkeypatch.setattr(cd, "record", down)
    await cd.run_once(Model(), crm, CFG, now=T0 + 20 * MIN)
    monkeypatch.setattr(cd, "record", good_record)
    await cd.run_once(Model(), crm, CFG, now=T0 + 21 * MIN)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_two_servers_during_a_deploy_send_one_report(crm, rows):
    async def other_server():
        await cd.run_once(Model(), crm, CFG, now=T0 + 20 * MIN)

    await say(crm, "how do I list?", T0)
    await cd.run_once(Model(during=other_server), crm, CFG, now=T0 + 20 * MIN)
    assert len(rows) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("feedback,expected", [(CFG, 1), (None, 0)])
async def test_the_dm_agent_opens_a_conversation_only_for_a_reported_ip(crm, tmp_path, feedback, expected):
    persona = tmp_path / "p.json"
    persona.write_text(json.dumps({"greeting_bubbles": ["Hi"], "system_prompt": "x"}))
    agent = PersonaAgent(Model("answer"), crm, persona_path=str(persona), feedback=feedback)
    await agent.respond(crm_key="ig_9", user_message="how do I list?", message_id="m1")
    open_now = await crm.list_open_conversations("ria")
    assert len(open_now) == expected
    if expected:
        assert len(await crm.get_messages_since("ig_9", since=open_now[0][1])) == 2


def _said(text, role="user"):
    return ConversationMessage(role=role, content=text, at=T0)


@pytest.mark.parametrize("text", ["+852 9123 4567", "my whatsapp is 60123456789", "012-345 6789 thanks", "91234567"])
def test_phone_numbers_are_found(text):
    assert len(cd.phone_numbers([_said(text)])) == 1


@pytest.mark.parametrize("text", ["open 2026-12-23", "HKD 280", "we have 1200 customers", "10:00-18:00", "budget is 1,500,000",
                                  "https://example.com/p/1234567890"])
def test_ordinary_numbers_are_not_phones(text):
    assert cd.phone_numbers([_said(text)]) == ()


def test_only_the_customers_numbers_count_and_repeats_collapse():
    chat = [_said("+852 9123 4567"), _said("+85291234567"), _said("+60 12 345 6789", role="chloe")]
    assert cd.phone_numbers(chat) == ("+85291234567",)


def test_a_long_chat_fits_notion():
    body = cd._page_body("db", cd.Digest(headline="h"), "x" * 5000, "s", "2026-12-23")
    parts = body["properties"]["Message"]["rich_text"]
    assert len(parts) == 3 and all(len(p["text"]["content"]) <= 2000 for p in parts)


def test_ria_is_switched_on_with_a_capable_model():
    feedback = registry.get_ip("ria").feedback if hasattr(registry, "get_ip") else next(i for i in registry.all_ips() if i.id == "ria").feedback
    assert feedback.ig_account_id == "17841450970892002" and feedback.model == "gpt-6-luna"
