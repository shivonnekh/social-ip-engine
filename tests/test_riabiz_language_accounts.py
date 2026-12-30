"""RiaBiz English, Hong Kong, Spanish: a Page plus its linked Instagram, each in its own language."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from src.channels import comment_rules, conversation_digest, meta_client, meta_webhook, reconciliation
from src.ips import registry

HK_PAGE, HK_IG = "1543571922172731", "17841462069023596"
ES_PAGE, ES_IG = "1607418385778948", "17841439789297918"
EN_IG = "17841450970892002"
TW_PAGE, TW_IG = "1541977369000962", "17841413362805330"
ZH_PAGE, ZH_IG = "1532303576636579", "17841430313306022"
JACKIE_IG = "27252162571115149"
RIABIZ = registry.get("ria").channels
RIABIZ_IGS = {c.account_id for name, c in RIABIZ.items() if name.startswith("instagram")}


def _cjk(text: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in text)


@pytest.mark.parametrize("account,texts,expected", [
    (HK_PAGE, ("RiaBiz", "想上架", "點登記", "invite"), "免費上架"),
    (HK_IG, ("RiaBiz", "想上架", "點登記", "invite"), "免費上架"),
    (ES_PAGE, ("RiaBiz", "quiero registrar mi negocio", "Registro", "invite"), "Regístralo gratis"),
    (ES_IG, ("RiaBiz", "quiero registrar mi negocio", "Registro", "invite"), "Regístralo gratis"),
    (TW_PAGE, ("RiaBiz", "想上架", "怎麼登記", "註冊", "invite"), "免費上架"),
    (TW_IG, ("RiaBiz", "想上架", "怎麼登記", "註冊", "invite"), "免費上架"),
    (ZH_PAGE, ("RiaBiz", "想上架", "怎么登记", "注册", "invite"), "免费上架"),
    (ZH_IG, ("RiaBiz", "想上架", "怎么登记", "注册", "invite"), "免费上架"),
    (EN_IG, ("RiaBiz", "get listed", "想上架", "invite"), "List yours free"),
])
def test_keywords_answer_in_the_accounts_language(account, texts, expected):
    comment_rules._load_raw.cache_clear()
    for text in texts:
        rule = comment_rules.match(text, account_id=account)
        assert rule is not None and expected in rule.dm_text, (account, text)
        assert _cjk(rule.public_ack) == _cjk(expected)


@pytest.mark.parametrize("name", sorted(RIABIZ))
def test_every_account_is_fully_set_up(name):
    """Runs for every channel in ip.json, so a new language cannot be half connected."""
    channel, ip = RIABIZ[name], registry.get("ria")
    persona = json.loads(ip.persona_path.read_text(encoding="utf-8"))
    assert channel.reply_language
    assert channel.reply_language in persona["greeting_bubbles_by_language"] \
        or channel.reply_language == "English"
    assert channel.via_page == name.startswith("instagram")
    language = registry.account_language(channel.account_id)
    partners = [c for c in RIABIZ.values() if c.token_env == channel.token_env]
    assert len(partners) == 2, "a Facebook Page and its Instagram share one token"
    assert {registry.account_language(c.account_id) for c in partners} == {language}
    comment_rules._load_raw.cache_clear()
    rule = comment_rules.match("RiaBiz", account_id=channel.account_id)
    assert rule is not None and rule.language == language and rule.public_ack
    assert len(rule.dm_text.encode("utf-8")) <= 1000  # Instagram's limit


def _capture(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"id": "1", "username": "mei"})
    real = httpx.AsyncClient
    monkeypatch.setattr(meta_client.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    for name in ("IG_GRAPH_BASE", "META_GRAPH_BASE", "FB_GRAPH_BASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN_RIABIZ_YUE", "hk-page-token")
    monkeypatch.setenv("IG_USER_ID_RIABIZ_YUE", HK_IG)
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN_RIABIZ_EN", "en-page-token")
    monkeypatch.setenv("IG_USER_ID_RIA", EN_IG)
    monkeypatch.setenv("IG_PAGE_ACCESS_TOKEN_JACKIE", "jackie-ig-token")
    monkeypatch.setenv("IG_USER_ID_JACKIE", JACKIE_IG)
    return calls


@pytest.mark.asyncio
async def test_hk_instagram_sends_through_its_page(monkeypatch):
    calls = _capture(monkeypatch)
    assert (await meta_client.send_dm("9", "hi", account_id=HK_IG)).ok
    assert (await meta_client.send_private_reply("c1", "hi", account_id=HK_IG)).ok
    assert (await meta_client.reply_to_comment("c1", "hi", account_id=HK_IG)).ok
    assert await meta_client.get_ig_username("9", account_id=HK_IG) == "mei"
    assert {c.url.host for c in calls} == {"graph.facebook.com"}
    assert {c.url.params["access_token"] for c in calls} == {"hk-page-token"}
    assert [c.url.path.split("/", 2)[2] for c in calls] == ["me/messages", "me/messages", "c1/replies", "9"]


@pytest.mark.asyncio
async def test_english_instagram_uses_its_page_and_jackie_keeps_his_own_login(monkeypatch):
    calls = _capture(monkeypatch)
    assert (await meta_client.send_dm("9", "hi", account_id=EN_IG)).ok
    assert (await meta_client.send_dm("9", "hi", account_id=JACKIE_IG)).ok
    assert [(c.url.host, c.url.params["access_token"]) for c in calls] == [
        ("graph.facebook.com", "en-page-token"), ("graph.instagram.com", "jackie-ig-token")]
    assert calls[1].url.path.endswith(f"/{JACKIE_IG}/messages")


@pytest.mark.asyncio
async def test_publishing_to_the_english_instagram_uses_the_same_connection(monkeypatch):
    from src.channels import ig_publish
    calls = _capture(monkeypatch)
    await ig_publish.publish_container("c1", account_id=EN_IG)
    assert (calls[0].url.host, calls[0].url.path.split("/", 2)[2]) == (
        "graph.facebook.com", f"{EN_IG}/media_publish")


def _dm(account: str, mid: str) -> dict:
    return {"id": account, "messaging": [{
        "sender": {"id": "9"}, "recipient": {"id": account}, "message": {"mid": mid, "text": "hi"}}]}


def test_each_account_is_answered_on_exactly_one_route(monkeypatch):
    """Both apps may report the same message; two answers would be two replies."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.channels import instagram
    seen = []

    async def handle(dm, pipeline):
        seen.append(dm.recipient_id)
    monkeypatch.setattr(meta_webhook, "handle_dm", handle)
    monkeypatch.setattr(instagram, "_pipeline_ref", object())
    monkeypatch.setenv("IG_ENABLED", "true")
    monkeypatch.setenv("FB_APP_SECRET", "fb")
    monkeypatch.setenv("META_APP_SECRET", "ig")
    app = FastAPI()
    app.include_router(instagram.router)

    def post(path, secret):
        seen.clear()
        raw = json.dumps({"object": "instagram", "entry": [
            _dm(account, f"{path}-{account}") for account in (*RIABIZ_IGS, JACKIE_IG)]}).encode()
        header = "sha256=" + hmac.new(secret, raw, hashlib.sha256).hexdigest()
        with TestClient(app) as client:
            return client.post(path, content=raw, headers={"X-Hub-Signature-256": header}).status_code

    assert post("/webhook/instagram-page", b"fb") == 200 and sorted(seen) == sorted(RIABIZ_IGS)
    assert post("/webhook/instagram", b"ig") == 200 and seen == [JACKIE_IG]
    assert post("/webhook/instagram-page", b"ig") == 401 and seen == []


def test_every_riabiz_instagram_goes_through_its_page():
    assert registry.via_page_accounts() == RIABIZ_IGS


def test_missed_comments_are_swept_on_every_instagram_account():
    assert RIABIZ_IGS <= set(reconciliation._active_ig_accounts())


@pytest.mark.asyncio
async def test_report_finds_the_username_on_whichever_account_they_wrote_to(monkeypatch):
    async def lookup(igsid, *, account_id):
        return "mei" if account_id == HK_IG else ""
    monkeypatch.setattr(meta_client, "get_ig_username", lookup)
    assert await conversation_digest.sender_label(registry.get("ria").feedback, "ig_9") == "@mei (ig_9)"
