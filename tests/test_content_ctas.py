"""Each piece of content can have its own keyword, its own reply and its own follow-up chat."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.channels import comment_rules, content_ctas, meta_client, meta_webhook
from src.channels.chloe_agent import PersonaAgent
from src.channels.meta_events import IncomingComment, IncomingDM
from src.crm.models import User
from src.ips import registry

EN_IG, EN_PAGE = "17841450970892002", "1367542106453642"
ES_IG = "17841439789297918"
HK_IG, JACKIE_IG = "17841462069023596", "27252162571115149"

CONTENT = [
    {"id": "menu-tips", "replies": {
        "en": {"keywords": ["menu"], "dm_text": "Menu guide", "public_ack": "Sent!",
               "follow_up": "FOLLOW-UP-MENU"},
        "yue": {"keywords": ["餐牌", "menu"], "dm_text": "餐牌攻略"}}},
    {"id": "one-post", "replies": {
        "en": {"keywords": ["menu"], "posts": ["post-7"], "dm_text": "Only for post 7"}}},
    {"id": "ask-ai", "replies": {
        "en": {"keywords": ["ai"], "mode": "ai", "follow_up": "FOLLOW-UP-AI"}}},
    {"id": "starter", "replies": {
        "en": {"keywords": ["start", "recipe"], "dm_text": "Starter"},
        "es": {"keywords": ["menu"], "dm_text": "Guía del menú"}}},
]


class _CRM:
    def __init__(self):
        self.users = {}

    async def get_user(self, key):
        return self.users.get(key)

    async def get_or_create_user(self, key):
        return self.users.setdefault(key, User(phone=key))

    async def save_user(self, user):
        self.users[user.phone] = user

    async def append_message(self, key, message):
        user = await self.get_or_create_user(key)
        self.users[key] = user.with_updates(
            conversation_history=[*user.conversation_history, message])


class _Client:
    """Stands in for the model and keeps the instructions it was given."""

    def __init__(self):
        self.systems, self.messages = [], self

    async def create(self, *, system, **_):
        self.systems.append(system)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="AI answer")])


@pytest.fixture
def world(monkeypatch):
    replies, problems = content_ctas.parse(CONTENT, registry.get("ria"))
    assert problems == []
    monkeypatch.setattr(content_ctas, "load", lambda: replies)
    for pause in ("_MEDIA_PAUSE_S", "_BUBBLE_PAUSE_S"):
        monkeypatch.setattr(meta_webhook, pause, 0.0)
    sent, crm, client = [], _CRM(), _Client()

    def fake(kind):
        async def send(_target, text, **_):
            sent.append((kind, text))
            return meta_client.SendResult(True)
        return send

    monkeypatch.setattr(meta_client, "send_private_reply", fake("private"))
    monkeypatch.setattr(meta_client, "reply_to_comment", fake("public"))
    monkeypatch.setattr(meta_client, "send_dm", fake("dm"))
    agent = PersonaAgent(client=client, crm=crm, persona_path=registry.get("ria").persona_path)
    monkeypatch.setattr(meta_webhook, "_get_agent", lambda _account: agent)

    async def tcm_pipeline(**_):
        raise AssertionError("RiaBiz content must never reach the TCM pipeline")

    return SimpleNamespace(
        sent=sent, crm=crm, client=client,
        pipeline=SimpleNamespace(_crm=crm, run_turn=tcm_pipeline))


def _comment(text, post="post-1", cid="c1", account=EN_IG):
    return IncomingComment(platform="instagram", comment_id=cid, text=text, from_id="U1",
                           from_username="amy", media_id=post, recipient_id=account)


def _dm(text, mid="m1", account=EN_IG):
    return IncomingDM(
        platform="instagram", sender_id="U1", message_id=mid, text=text, recipient_id=account,
        timestamp=0)


@pytest.mark.parametrize("account,text,post,expected", [
    (EN_IG, "Menu please", "post-1", "menu-tips"),
    (EN_PAGE, "menu", "post-1", "menu-tips"),
    (EN_IG, "menu", "post-7", "one-post"),       # a post's own reply wins on that post
    (EN_IG, "menu", "", "menu-tips"),            # a DM has no post
    (HK_IG, "想要menu呀", "post-1", "menu-tips"),  # no spaces in Chinese
    (EN_IG, "AI", "post-1", "ask-ai"),
    (EN_PAGE, "menu", f"{EN_PAGE}_post-7", "one-post"),  # Facebook puts the Page id in front
    (EN_IG, "recpie", "post-1", "starter"),              # one typo
    (ES_IG, "Quiero el menú", "post-1", "starter"),      # accents do not matter
])
def test_the_right_content_answers(world, account, text, post, expected):
    assert comment_rules.match(text, account_id=account, post_id=post).content_id == expected


def test_each_language_has_its_own_reply(world):
    assert comment_rules.match("menu", account_id=EN_IG).dm_text == "Menu guide"
    assert comment_rules.match("menu", account_id=HK_IG).dm_text == "餐牌攻略"


def test_content_stays_off_other_accounts_and_out_of_longer_words(world):
    other = comment_rules.match("menu", account_id=JACKIE_IG)
    assert other is None or not other.content_id
    for text in ("I paid", "I restarted it", "smart idea"):
        rule = comment_rules.match(text, account_id=EN_IG)
        assert rule is None or not rule.content_id, text


def test_general_keywords_still_work(world):
    rule = comment_rules.match("RiaBiz", account_id=EN_IG)
    assert not rule.content_id and "riabiz.ai/welcome" in rule.dm_text


async def test_comment_sends_the_reply_then_the_ai_knows_why_they_came(world):
    await meta_webhook.handle_comment(_comment("menu"), world.pipeline)
    assert world.sent == [("private", "Menu guide"), ("public", "Sent!")]
    assert world.client.systems == []

    await meta_webhook._dispatch_dm(_dm("how do I start?"), world.pipeline)
    assert "FOLLOW-UP-MENU" in world.client.systems[-1]
    assert world.sent[-1] == ("dm", "AI answer")


async def test_a_new_keyword_works_in_an_ongoing_chat_but_only_once(world):
    await meta_webhook._dispatch_dm(_dm("what is this?"), world.pipeline)
    assert "FOLLOW-UP" not in world.client.systems[-1]
    await meta_webhook._dispatch_dm(_dm("menu", "m2"), world.pipeline)
    await meta_webhook._dispatch_dm(_dm("menu", "m3"), world.pipeline)
    texts = [text for _, text in world.sent]
    assert texts.count("Menu guide") == 1 and texts[-1] == "AI answer"


async def test_ai_mode_uses_the_accounts_own_ai_and_remembers(world):
    await meta_webhook.handle_comment(_comment("ai"), world.pipeline)
    await meta_webhook._dispatch_dm(_dm("tell me more"), world.pipeline)
    assert len(world.client.systems) == 2
    assert all("FOLLOW-UP-AI" in system for system in world.client.systems)


async def test_the_latest_content_replaces_the_earlier_one(world):
    await meta_webhook.handle_comment(_comment("menu"), world.pipeline)
    await meta_webhook._dispatch_dm(_dm("ai"), world.pipeline)
    await meta_webhook._dispatch_dm(_dm("tell me more", "m2"), world.pipeline)
    assert "FOLLOW-UP-AI" in world.client.systems[-1]
    assert "FOLLOW-UP-MENU" not in world.client.systems[-1]


async def test_ai_mode_answers_a_comment_in_one_private_message(world):
    """Meta may refuse a second message until the person writes back."""
    await meta_webhook.handle_comment(_comment("ai"), world.pipeline)
    assert [kind for kind, _ in world.sent] == ["private"]
    assert world.sent[0][1].endswith("AI answer") and world.sent[0][1] != "AI answer"


async def test_ai_failure_on_a_comment_sends_nothing_so_it_can_be_retried(world, monkeypatch):
    async def down(**_):
        raise RuntimeError("model down")
    monkeypatch.setattr(world.client, "create", down)
    sent = await meta_webhook._comment_via_account_agent(
        _comment("ai"), comment_rules.match("ai", account_id=EN_IG))
    assert sent is False and world.sent == []


async def test_spanish_dm_gets_the_reply(world):
    await meta_webhook._dispatch_dm(_dm("Quiero el menú por favor", account=ES_IG), world.pipeline)
    assert world.sent == [("dm", "Guía del menú")]


async def test_a_question_naming_the_content_goes_to_the_ai_with_its_notes(world):
    await meta_webhook._dispatch_dm(_dm("does the menu work for a salon?"), world.pipeline)
    assert "FOLLOW-UP-MENU" in world.client.systems[-1]


def test_a_long_first_message_keeps_the_answer():
    assert content_ctas.join_to_fit(["你" * 300, "answer " * 30]) == "answer " * 30


@pytest.mark.parametrize("reply,problem", [
    ({"keywords": ["a"], "dm_text": "你" * 334}, "too long"),
    ({"dm_text": "x"}, "'keywords' is empty"),
    ({"keywords": ["a"]}, "needs 'dm_text'"),
    ({"keywords": ["a"], "mode": "ai"}, "needs 'follow_up'"),
    ({"keywords": ["a"], "mode": "ai", "follow_up": "x", "dm_text": "y"}, "must be empty"),
    ({"keywords": ["a"], "mode": "call"}, "'mode' must be"),
    ({"keywords": ["a"], "dm_text": "x", "dmtext": "y"}, "unknown field"),
    ({"keywords": "a", "dm_text": "x"}, "must be a list"),
    ({"keywords": ["menu"], "dm_text": "x"}, "already used by 'good'"),
])
def test_a_broken_entry_is_reported_and_the_rest_still_work(reply, problem):
    good = {"id": "good", "replies": {"en": {"keywords": ["menu"], "dm_text": "ok"}}}
    replies, problems = content_ctas.parse(
        [good, {"id": "bad", "replies": {"en": reply}}], registry.get("ria"))
    assert [r.content_id for r in replies] == ["good"]
    assert len(problems) == 1 and problem in problems[0]


def test_an_unknown_language_is_reported():
    entry = {"id": "x", "replies": {"fr": {"keywords": ["a"], "dm_text": "x"}}}
    assert "no account in this language" in content_ctas.parse([entry], registry.get("ria"))[1][0]


def test_the_file_is_read_from_disk_and_picks_up_edits(monkeypatch, tmp_path):
    path = tmp_path / content_ctas.FILENAME
    ip = replace(registry.get("ria"), root_dir=tmp_path)
    monkeypatch.setattr(content_ctas.ip_registry, "all_ips", lambda records=None: (ip,))
    assert content_ctas.load() == ()
    path.write_text("not json", encoding="utf-8")
    assert content_ctas.load() == ()
    path.write_text(json.dumps(CONTENT), encoding="utf-8")
    assert {r.content_id for r in content_ctas.load()} == {r["id"] for r in CONTENT}


def test_shipped_content_has_no_problems():
    for ip in registry.all_ips():
        path = ip.root_dir / content_ctas.FILENAME
        if path.exists():
            assert content_ctas.parse(json.loads(path.read_text(encoding="utf-8")), ip)[1] == []
