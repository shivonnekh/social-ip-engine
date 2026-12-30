"""RiaBiz's English Facebook Page answers like its Instagram, with its own credentials."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.channels import comment_rules, conversation_digest, dock_notify, meta_client, meta_webhook
from src.ips import registry

PAGE = "1367542106453642"
JACKIE_PAGE = "528216523715336"


def test_page_belongs_to_ria_and_gets_her_persona():
    ip = registry.for_account(PAGE)
    assert ip is not None and ip.id == "ria"
    assert PAGE in {c.account_id for c in registry.persona_dm_channels(ip)}


def test_page_sends_with_its_own_token_not_jackies(monkeypatch):
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN", "jackie-token")
    monkeypatch.setenv("FB_PAGE_ID", JACKIE_PAGE)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN_RIABIZ_EN", "riabiz-token")
    monkeypatch.setenv("FB_PAGE_ID_RIABIZ_EN", PAGE)
    creds = meta_client._creds("facebook", PAGE)
    assert (creds.token, creds.sender_id) == ("riabiz-token", PAGE)
    assert meta_client._creds("facebook", JACKIE_PAGE).token == "jackie-token"


def test_comment_keywords_work_on_the_page_and_not_on_jackies():
    comment_rules._load_raw.cache_clear()
    for text in ("RiaBiz", "Get listed!", "想上架", "invite"):
        rule = comment_rules.match(text, account_id=PAGE)
        assert rule is not None and "https://riabiz.ai/welcome" in rule.dm_text, text
        other = comment_rules.match(text, account_id=JACKIE_PAGE)
        assert other is None or "riabiz.ai" not in other.dm_text


def test_the_pages_own_comments_are_ignored():
    own = SimpleNamespace(from_id=PAGE, recipient_id=PAGE)
    assert meta_webhook.is_own_comment(own)


def test_instagram_posts_are_not_mirrored_to_the_page(monkeypatch):
    """Shivonne posts to her language Pages herself; linking replies must not start auto-posting."""
    from src import notion_publish
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN_RIABIZ_EN", "t")
    monkeypatch.setenv("FB_PAGE_ID_RIABIZ_EN", PAGE)
    assert notion_publish._fb_account_for_ig_account("17841450970892002") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("name,label", [
    ("Mei Tan", "Mei Tan on Facebook (fb_9)"), ("", "Facebook (fb_9)"),
])
async def test_report_names_the_facebook_sender(monkeypatch, name, label):
    async def lookup(psid, *, account_id):
        assert (psid, account_id) == ("9", PAGE)
        return name
    monkeypatch.setattr(meta_client, "get_fb_name", lookup)
    assert await conversation_digest.sender_label(registry.get("ria").feedback, "fb_9") == label


def test_dock_alert_says_facebook():
    text = dock_notify.build_text(
        headline="h", kind="Question", brief="b", sender="Facebook (fb_9)", link="")
    assert text.startswith("RiaBiz on Facebook")


# ── Each Page answers in its own language (Shivonne, 2026-12-30) ──────────────

class _Llm:
    def __init__(self):
        self.systems: list[str] = []
        self.messages = self

    async def create(self, *, system, **_):
        self.systems.append(system)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")])


class _Crm:
    async def get_user(self, key):
        return None

    async def get_or_create_user(self, key):
        return SimpleNamespace(conversation_history=[])

    async def append_message(self, key, message):
        return None


def _agent(llm, language, path=None):
    from src.channels.chloe_agent import PersonaAgent
    return PersonaAgent(llm, _Crm(), reply_language=language,
                        persona_path=path or str(registry.get("ria").persona_path))


def test_only_the_english_page_has_a_fixed_language():
    channels = registry.get("ria").channels
    assert channels["facebook_en"].reply_language == "English"
    assert channels["instagram"].reply_language == ""


@pytest.mark.asyncio
async def test_page_language_is_the_last_word_in_the_prompt():
    llm = _Llm()
    await _agent(llm, "English").respond(crm_key="fb_1", user_message="几多钱？")
    assert "Always reply in English, whatever language" in llm.systems[0][-500:]
    await _agent(llm, "").respond(crm_key="ig_1", user_message="几多钱？")
    assert "This page is in" not in llm.systems[1]


@pytest.mark.asyncio
async def test_greeting_follows_the_page_language(tmp_path):
    import json
    path = tmp_path / "persona.json"
    path.write_text(json.dumps({
        "greeting_bubbles": ["Hi"], "greeting_bubbles_by_language": {"Spanish": ["Hola"]}}))
    for language, greeting in (("Spanish", "Hola"), ("English", "Hi"), ("", "Hi")):
        reply = await _agent(_Llm(), language, str(path)).respond(crm_key="fb_1", user_message="hi")
        assert reply.bubbles == [greeting]


def test_chinese_keyword_on_the_english_page_answers_in_english():
    comment_rules._load_raw.cache_clear()
    rule = comment_rules.match("想上架", account_id=PAGE)
    assert not any("一" <= ch <= "鿿" for ch in rule.dm_text + rule.public_ack)
    assert "免費上架" in comment_rules.match("想上架", account_id="17841450970892002").dm_text


@pytest.mark.parametrize("sender,channel", [
    ("Mei Tan on Facebook (fb_9)", "Facebook DM"), ("Facebook (fb_9)", "Facebook DM"),
    ("@shiv (ig_1)", "Instagram DM"), ("ig_1", "Instagram DM"),
])
def test_notion_row_names_the_right_channel(sender, channel):
    digest = conversation_digest.Digest(headline="h")
    row = conversation_digest._page_body("db", digest, "b", sender, "2026-12-30T00:00:00Z")
    assert row["properties"]["Channel"]["select"]["name"] == channel
