"""A content reply can be limited by the post's caption, so nobody has to copy a post id."""

from __future__ import annotations

import logging

import httpx
import pytest

from src.channels import comment_drafts, comment_rules, content_ctas, meta_client, meta_webhook
from src.ips import registry
from tests.test_content_ctas import (
    EN_IG, EN_PAGE, ES_IG, HK_IG, JACKIE_IG, _comment, _dm, world,  # noqa: F401
)

ZH_IG = "17841430313306022"
CAPTION = "Is your business on ChatGPT?  Comment YES or NO 👇"


def _pair(language, yes, no, caption="on chatgpt?"):
    return [
        {"id": f"yes-{language}", "replies": {language: {
            "keywords": yes, "caption_match": caption, "dm_text": "You said yes",
            "follow_up": f"FOLLOW-UP-YES-{language}"}}},
        {"id": f"no-{language}", "replies": {language: {
            "keywords": no, "caption_match": caption, "dm_text": "You said no",
            "follow_up": f"FOLLOW-UP-NO-{language}"}}},
    ]


CONTENT = [
    *_pair("en", ["yes"], ["no"]),
    *_pair("yue", ["有"], ["冇", "沒有", "没有"]),
    *_pair("zh", ["有"], ["沒有", "没有"]),
    *_pair("es", ["sí"], ["no"]),
]


def _use(monkeypatch, content):
    replies, problems = content_ctas.parse(content, registry.get("ria"))
    assert problems == []
    monkeypatch.setattr(content_ctas, "load", lambda: replies)


@pytest.fixture
def captions(world, monkeypatch):  # noqa: F811
    """The YES/NO content, with the caption lookup faked. ``value=None`` is a failed lookup."""
    _use(monkeypatch, CONTENT)

    class Lookup:
        value: str | None = CAPTION
        calls: list = []

        async def __call__(self, post_id, *, platform, account_id):
            self.calls.append((platform, account_id, post_id))
            return self.value

    lookup = Lookup()
    lookup.calls = []
    monkeypatch.setattr(meta_client, "get_post_caption", lookup)
    monkeypatch.setattr(meta_webhook, "_CAPTION_RETRY_PAUSES_S", (0, 0))
    monkeypatch.setattr(comment_drafts, "notes_for", lambda _account: ())  # keyword replies only
    return lookup


def _id(text, account=EN_IG, post="post-1", caption=CAPTION):
    rule = comment_rules.match(text, account_id=account, post_id=post, caption=caption)
    return rule.content_id if rule else ""


@pytest.mark.parametrize("account,text,expected", [
    (EN_IG, "Yes", "yes-en"),
    (EN_IG, "YES!", "yes-en"),
    (EN_IG, "no", "no-en"),
    (EN_IG, "No, it wasn't there", "no-en"),
    (HK_IG, "有", "yes-yue"),
    (HK_IG, "冇", "no-yue"),
    (HK_IG, "沒有", "no-yue"),
    (HK_IG, "没有", "no-yue"),
    (ZH_IG, "有", "yes-zh"),
    (ZH_IG, "没有", "no-zh"),
    (ES_IG, "Sí", "yes-es"),
    (ES_IG, "si", "yes-es"),
    (ES_IG, "SÍ", "yes-es"),
])
def test_short_answers(captions, account, text, expected):
    assert _id(text, account) == expected


@pytest.mark.parametrize("caption", ["", "Another video about menus", "on chat gpt?"])
def test_never_fires_without_a_matching_caption(captions, caption):
    assert not _id("yes", caption=caption)


def test_never_fires_without_a_post(captions):
    assert not _id("yes", post="", caption="")


async def test_never_fires_in_a_dm(captions, world):  # noqa: F811
    await meta_webhook._dispatch_dm(_dm("yes"), world.pipeline)
    assert ("dm", "You said yes") not in world.sent
    assert "FOLLOW-UP-YES" not in world.client.systems[-1]


def test_the_caption_is_normalised_on_both_sides(monkeypatch):
    _use(monkeypatch, _pair("en", ["yes"], ["no"], caption="  On   CHATGPT "))
    assert _id("yes", caption="is it ｏｎ\n\tChatGpt?") == "yes-en"


@pytest.mark.parametrize("post,caption,expected", [
    ("post-7", "", "both"),            # the id alone is enough
    ("page_post-7", "", "both"),
    ("post-1", "spring menu", "both"),  # the caption alone is enough
    ("post-1", "autumn", ""),
])
def test_either_the_post_or_the_caption_is_enough(monkeypatch, post, caption, expected):
    _use(monkeypatch, [{"id": "both", "replies": {"en": {
        "keywords": ["yes"], "posts": ["post-7"], "caption_match": "spring", "dm_text": "x"}}}])
    assert _id("yes", post=post, caption=caption) == expected


def test_the_longest_caption_match_wins_and_tied_rules_beat_general_ones(monkeypatch):
    def entry(content_id, **extra):
        return {"id": content_id, "replies": {
            "en": {"keywords": ["yes"], "dm_text": content_id, **extra}}}

    _use(monkeypatch, [
        entry("anywhere"), entry("short", caption_match="chatgpt"),
        entry("long", caption_match="business on chatgpt")])
    assert _id("yes") == "long"
    assert _id("yes", caption="chatgpt tips") == "short"
    assert _id("yes", caption="menus") == "anywhere"


@pytest.mark.parametrize("value", ["", "   ", 7, ["a"], None])
def test_a_bad_caption_match_is_reported(value):
    entry = {"id": "bad", "replies": {"en": {
        "keywords": ["yes"], "dm_text": "x", "caption_match": value}}}
    replies, problems = content_ctas.parse([entry], registry.get("ria"))
    assert replies == () and "caption_match" in problems[0]


@pytest.mark.parametrize("first,second,clash", [
    ({"caption_match": "Spring"}, {"caption_match": " spring "}, True),
    ({"caption_match": "spring"}, {"caption_match": "autumn"}, False),
    ({"caption_match": "spring"}, {}, False),
    ({}, {"caption_match": "spring"}, False),
    ({"posts": ["1"]}, {"caption_match": "spring"}, False),
    ({"posts": ["1"], "caption_match": "a"}, {"posts": ["1"], "caption_match": "b"}, True),
])
def test_clashes(first, second, clash):
    entries = [{"id": name, "replies": {"en": {"keywords": ["yes"], "dm_text": "x", **extra}}}
               for name, extra in (("one", first), ("two", second))]
    assert bool(content_ctas.parse(entries, registry.get("ria"))[1]) is clash


async def test_a_comment_under_the_right_video_gets_the_reply(captions, world):  # noqa: F811
    await meta_webhook.handle_comment(_comment("Yes"), world.pipeline)
    assert world.sent == [("private", "You said yes")]
    assert captions.calls == [("instagram", EN_IG, "post-1")]


@pytest.mark.parametrize("text,account", [("great video", EN_IG), ("yes", JACKIE_IG)])
async def test_no_lookup_without_a_candidate_keyword(captions, world, text, account):  # noqa: F811
    await meta_webhook.handle_comment(_comment(text, account=account), world.pipeline)
    assert captions.calls == []


class _Claims:
    def __init__(self, crm):
        self.keys = set()
        crm.try_claim_webhook_event = self.claim
        crm.release_webhook_event = self.release

    async def claim(self, key, _kind):
        new = key not in self.keys
        self.keys.add(key)
        return new

    async def release(self, key):
        self.keys.discard(key)


async def test_a_failed_lookup_sends_nothing_and_can_be_retried(
    captions, world, monkeypatch,  # noqa: F811
):
    claims, unmatched = _Claims(world.crm), []

    async def handle_unmatched(comment, _pipeline):
        unmatched.append(comment)

    monkeypatch.setattr(
        meta_webhook.unmatched_comment, "handle_unmatched_comment", handle_unmatched)
    captions.value = None
    await meta_webhook.handle_comment(_comment("yes"), world.pipeline)
    assert world.sent == [] and unmatched == [] and claims.keys == set()

    captions.value = CAPTION
    await meta_webhook.handle_comment(_comment("yes"), world.pipeline)
    assert world.sent == [("private", "You said yes")] and len(claims.keys) == 2


async def test_other_rules_still_work_when_the_lookup_fails(captions, world):  # noqa: F811
    captions.value = None
    await meta_webhook.handle_comment(_comment("yes, get listed"), world.pipeline)
    assert [kind for kind, _ in world.sent][0] == "private"
    assert "riabiz.ai" in world.sent[0][1]


@pytest.mark.parametrize("account,answer,language,trigger", [
    (EN_IG, "yes", "en", "GET LISTED"),
    (EN_IG, "no", "en", "GET LISTED"),
    (HK_IG, "冇", "yue", "上架"),
    (ZH_IG, "没有", "zh", "上架"),
    (ES_IG, "Sí", "es", "REGISTRAR"),
])
async def test_the_next_dm_reaches_the_ai_with_the_follow_up(
    captions, world, account, answer, language, trigger,  # noqa: F811
):
    await meta_webhook.handle_comment(_comment(answer, account=account), world.pipeline)
    await meta_webhook._dispatch_dm(_dm(trigger, account=account), world.pipeline)
    side = "NO" if answer in ("no", "冇", "没有") else "YES"
    assert f"FOLLOW-UP-{side}-{language}" in world.client.systems[-1]
    assert world.sent[-1] == ("dm", "AI answer")


# -- the Graph call ----------------------------------------------------------


@pytest.fixture
def graph(monkeypatch):
    """Answers Graph GETs from ``state['response']``; nothing leaves the machine."""
    state = {"response": httpx.Response(200, json={}), "requests": [], "timeouts": []}
    real = httpx.AsyncClient

    def handler(request):
        state["requests"].append(request)
        if isinstance(state["response"], Exception):
            raise state["response"]
        return state["response"]

    def client(*, timeout):
        state["timeouts"].append(timeout)
        return real(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(meta_client.httpx, "AsyncClient", client)
    for platform in ("instagram", "facebook"):
        for account in (EN_IG, EN_PAGE, JACKIE_IG):
            envs = registry.token_envs_for_account(account)
            monkeypatch.setenv(envs[0], envs[0])
    for var in ("IG_GRAPH_BASE", "META_GRAPH_BASE", "FB_GRAPH_BASE", "META_GRAPH_VERSION"):
        monkeypatch.delenv(var, raising=False)
    meta_client._captions.clear()
    yield state
    meta_client._captions.clear()


@pytest.mark.parametrize("platform,account,post,host,field", [
    ("instagram", EN_IG, "111", "graph.facebook.com", "caption"),  # through its Page
    ("instagram", JACKIE_IG, "222", "graph.instagram.com", "caption"),
    ("facebook", EN_PAGE, f"{EN_PAGE}_333", "graph.facebook.com", "message"),
])
async def test_each_platform_asks_for_its_own_field(graph, platform, account, post, host, field):
    graph["response"] = httpx.Response(200, json={field: "Spring menu"})
    for _ in range(2):  # the second answer comes from memory
        assert await meta_client.get_post_caption(
            post, platform=platform, account_id=account) == "Spring menu"
    (request,) = graph["requests"]
    assert request.url.host == host and request.url.path.endswith(f"/{post}")
    assert request.url.params["fields"] == field
    assert request.url.params["access_token"] == registry.token_envs_for_account(account)[0]
    assert graph["timeouts"] == [5.0]


@pytest.mark.parametrize("failure", [
    httpx.Response(400, json={"error": {"message": "nope"}}),
    httpx.Response(200, text="<html>"),
    httpx.Response(200, json=[]),
    httpx.ConnectTimeout("slow"),
])
async def test_a_failure_is_logged_and_not_remembered(graph, failure, caplog):
    graph["response"] = failure
    with caplog.at_level(logging.ERROR):
        assert await meta_client.get_post_caption(
            "1", platform="instagram", account_id=EN_IG) is None
    assert "caption lookup failed" in caplog.text and "token" not in caplog.text.lower()
    graph["response"] = httpx.Response(200, json={"caption": "back"})
    assert await meta_client.get_post_caption("1", platform="instagram", account_id=EN_IG) == "back"


async def test_a_post_without_text_is_an_empty_caption_and_no_post_asks_nothing(graph):
    assert await meta_client.get_post_caption("1", platform="instagram", account_id=EN_IG) == ""
    assert await meta_client.get_post_caption("", platform="instagram", account_id=EN_IG) == ""
    assert len(graph["requests"]) == 1


async def test_the_memory_is_bounded(graph, monkeypatch):
    monkeypatch.setattr(meta_client, "_CAPTION_CACHE_MAX", 2)
    for post in ("1", "2", "3"):
        await meta_client.get_post_caption(post, platform="instagram", account_id=EN_IG)
    assert [post for _, post in meta_client._captions] == ["2", "3"]


@pytest.fixture
def answers(monkeypatch):
    content = [
        *_pair("en", ["yes", "yes it did"], ["no", "nope"]),
        *_pair("yue", ["yes", "有"], ["no", "冇", "沒有"]),
        *_pair("es", ["sí"], ["no"]),
    ]
    for entry in content:
        for spec in entry["replies"].values():
            spec["whole_comment"] = True
    _use(monkeypatch, content)


@pytest.mark.parametrize("account,text,expected", [
    (EN_IG, "YES!! 🎉", "yes-en"),
    (EN_IG, " No. ", "no-en"),
    (EN_IG, "ＹＥＳ", "yes-en"),
    (EN_IG, "Yes, it did!", "yes-en"),
    (HK_IG, "有！", "yes-yue"),
    (HK_IG, "沒有😭", "no-yue"),
    (HK_IG, "yes", "yes-yue"),
    (ES_IG, "Si", "yes-es"),
    (ES_IG, "¡SÍ!", "yes-es"),
    (EN_IG, "No, yes it was", ""),
    (EN_IG, "yes but no reply", ""),
    (EN_IG, "👀", ""),
    (EN_IG, "", ""),
    (HK_IG, "未有", ""),
    (HK_IG, "有冇價錢", ""),
    (ES_IG, "si me ayudan", ""),
    (ES_IG, "No, si ya está", ""),
])
def test_a_whole_comment_answer_is_the_only_thing_said(answers, account, text, expected):
    assert _id(text, account=account) == expected


def test_whole_comment_must_be_true_or_false():
    entry = _pair("en", ["yes"], ["no"])[0]
    entry["replies"]["en"]["whole_comment"] = "yes"
    replies, problems = content_ctas.parse([entry], registry.get("ria"))
    assert replies == () and "whole_comment" in problems[0]


async def test_a_lookup_that_recovers_still_answers(captions, world, monkeypatch):  # noqa: F811
    answers = [None, None, CAPTION]

    async def flaky(*_args, **_kwargs):
        return answers.pop(0)

    monkeypatch.setattr(meta_client, "get_post_caption", flaky)
    await meta_webhook.handle_comment(_comment("yes"), world.pipeline)
    assert world.sent == [("private", "You said yes")] and answers == []


async def test_a_lookup_that_never_works_alerts_the_team(
    captions, world, monkeypatch,  # noqa: F811
):
    alerts = []

    async def alert(key, text):
        alerts.append((key, text))

    monkeypatch.setattr(meta_webhook, "send_ops_alert", alert)
    captions.value = None
    await meta_webhook.handle_comment(_comment("yes"), world.pipeline)
    assert world.sent == [] and len(captions.calls) == 3 and len(alerts) == 1
