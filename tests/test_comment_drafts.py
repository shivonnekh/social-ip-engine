"""Comments no keyword matched become drafts, and only an approved draft is ever posted."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from src import web
from src.channels import comment_drafts, meta_client, meta_webhook
from src.crm.repo import CRMRepo
from src.ips import registry
from tests.test_content_ctas import EN_IG, HK_IG, JACKIE_IG, _comment, world  # noqa: F401

NOTES = comment_drafts.notes_for(EN_IG)


class _Model:
    def __init__(self, **answer):
        self.answer, self.prompts = answer, []
        self.messages = self

    async def create(self, **kwargs):
        self.prompts.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])


@pytest.fixture
async def crm(tmp_path):
    repo = await CRMRepo.connect(tmp_path / "crm.db")
    yield repo
    await repo.close()


@pytest.fixture
def posts(monkeypatch):
    sent = []

    async def reply(comment_id, text, *, platform, account_id):
        sent.append((comment_id, text, platform, account_id))
        return meta_client.SendResult(posts_ok[0], "detail")

    posts_ok = [True]
    monkeypatch.setattr(meta_client, "reply_to_comment", reply)
    return SimpleNamespace(sent=sent, ok=posts_ok)


def _model(monkeypatch, **answer):
    model = _Model(**answer)
    monkeypatch.setattr(comment_drafts, "_client", model)
    return model


def test_every_account_finds_each_video_by_its_caption():
    for channel in registry.get("ria").channels.values():
        notes = comment_drafts.notes_for(channel.account_id)
        assert len(notes) >= 5
        for note in notes:
            assert comment_drafts.find_note(note.caption, notes) == note
            assert comment_drafts.find_note(note.caption + " 👇 !!", notes) == note
        assert comment_drafts.find_note("Happy new year from our team", notes) is None
        assert comment_drafts.find_note("", notes) is None


def test_other_brands_do_not_use_drafts():
    assert comment_drafts.notes_for(JACKIE_IG) == ()
    assert comment_drafts.notes_for("unknown") == ()


async def test_a_comment_becomes_a_draft_and_nothing_is_posted(crm, posts, monkeypatch):
    model = _model(monkeypatch, action="reply", reply="Send the day 14 text.", reason="片里有")
    comment = _comment("They still ignore me, what now?")
    await comment_drafts.draft_comment(comment, crm, NOTES[0].caption)
    [draft] = await crm.list_comment_drafts("pending")
    assert (draft["draft_text"], draft["content_id"]) == ("Send the day 14 text.", NOTES[0].id)
    assert NOTES[0].script in model.prompts[0]["system"]
    assert NOTES[1].script not in model.prompts[0]["system"]
    assert posts.sent == []


async def test_the_reply_language_follows_the_account(crm, monkeypatch):
    model = _model(monkeypatch, action="ignore", reply="", reason="")
    await comment_drafts.draft_comment(
        _comment("點樣做？", account=HK_IG), crm, comment_drafts.notes_for(HK_IG)[0].caption)
    assert "Hong Kong Cantonese" in model.prompts[0]["system"]
    assert await crm.list_comment_drafts("pending") == []
    assert len(await crm.list_comment_drafts("ignored")) == 1


@pytest.mark.parametrize("reply", [
    "", "Look at https://evil.example/x", "See riabiz.ai.evil.com", "去evil.com睇", "evil.xyz",
    "bit.ly/abc", "Call +60 12-345 6789",
    "x" * 401,
])
async def test_an_unsafe_reply_is_left_to_the_owner(crm, monkeypatch, reply):
    _model(monkeypatch, action="reply", reply=reply, reason="")
    await comment_drafts.draft_comment(_comment("how?"), crm, NOTES[0].caption)
    [draft] = await crm.list_comment_drafts("pending")
    assert draft["draft_text"] == "" and draft["reason"]


async def test_our_own_link_is_allowed(crm, monkeypatch):
    _model(monkeypatch, action="reply", reply="Yes: https://riabiz.ai/welcome.", reason="")
    await comment_drafts.draft_comment(_comment("where?"), crm, NOTES[0].caption)
    assert (await crm.list_comment_drafts("pending"))[0]["draft_text"]


async def test_a_broken_model_answer_or_unreadable_post_goes_to_the_owner(crm, monkeypatch):
    _model(monkeypatch, nonsense=1)
    await comment_drafts.draft_comment(_comment("how?"), crm, NOTES[0].caption)
    model = _model(monkeypatch, action="reply", reply="guess", reason="")
    other = _comment("and this?")
    await comment_drafts.draft_comment(
        type(other)(**{**other.__dict__, "comment_id": "c-other"}), crm, None)
    assert [d["draft_text"] for d in await crm.list_comment_drafts("pending")] == ["", ""]
    assert model.prompts == []


@pytest.mark.parametrize("text", ["😂😂", "@my.friend @other", "!!!"])
async def test_emoji_and_tags_cost_nothing(crm, monkeypatch, text):
    model = _model(monkeypatch, action="reply", reply="hi", reason="")
    await comment_drafts.draft_comment(_comment(text), crm, NOTES[0].caption)
    assert model.prompts == [] and await crm.list_comment_drafts("pending") == []


async def test_an_approved_draft_is_posted_once(crm, posts, monkeypatch):
    _model(monkeypatch, action="reply", reply="First try", reason="")
    comment = _comment("how?")
    await comment_drafts.draft_comment(comment, crm, NOTES[0].caption)
    assert (await comment_drafts.send_draft(crm, comment.comment_id, "Her wording"))[0]
    assert not (await comment_drafts.send_draft(crm, comment.comment_id, "Her wording"))[0]
    assert posts.sent == [(comment.comment_id, "Her wording", "instagram", EN_IG)]
    assert (await crm.list_comment_drafts("sent"))[0]["sent_text"] == "Her wording"


async def test_a_failed_post_is_not_retried_by_itself(crm, posts, monkeypatch):
    _model(monkeypatch, action="reply", reply="x", reason="")
    comment = _comment("how?")
    await comment_drafts.draft_comment(comment, crm, NOTES[0].caption)
    posts.ok[0] = False
    assert not (await comment_drafts.send_draft(crm, comment.comment_id, "x"))[0]
    assert not (await comment_drafts.send_draft(crm, comment.comment_id, "x"))[0]
    assert len(posts.sent) == 1 and len(await crm.list_comment_drafts("failed")) == 1


async def test_the_live_handler_drafts_instead_of_replying(world, monkeypatch):  # noqa: F811
    calls = []

    async def draft(comment, _crm, caption):
        calls.append((comment.text, caption))

    async def caption(*_args, **_kwargs):
        return NOTES[0].caption

    monkeypatch.setattr(comment_drafts, "draft_comment", draft)
    monkeypatch.setattr(meta_client, "get_post_caption", caption)
    await meta_webhook.handle_comment(_comment("My client never answers"), world.pipeline)
    assert calls == [("My client never answers", NOTES[0].caption)] and world.sent == []


def _request(crm, body=None, secret="right"):
    async def receive():
        return {"type": "http.request", "body": json.dumps(body or {}).encode()}

    app = SimpleNamespace(state=SimpleNamespace(crm=crm))
    return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "app": app,
                    "headers": [(b"x-sync-secret", secret.encode())]}, receive)


async def test_only_the_secret_opens_the_approval_route(crm, posts, monkeypatch):
    _model(monkeypatch, action="reply", reply="x", reason="")
    comment = _comment("how?")
    await comment_drafts.draft_comment(comment, crm, NOTES[0].caption)
    send = {"comment_id": comment.comment_id, "action": "send", "text": "ok"}
    decide, listing = web.admin_decide_comment_draft, web.admin_list_comment_drafts
    monkeypatch.delenv("NOTION_SYNC_SECRET", raising=False)
    assert (await decide(_request(crm, send, ""))).status_code == 401
    monkeypatch.setenv("NOTION_SYNC_SECRET", "right")
    assert (await decide(_request(crm, send, "wrong"))).status_code == 401
    assert (await listing(_request(crm, secret="wrong"))).status_code == 401
    assert (await decide(_request(crm, {**send, "text": " "}))).status_code == 400
    assert posts.sent == []
    assert (await decide(_request(crm, send))).status_code == 200
    assert (await decide(_request(crm, {**send, "action": "dismiss"}))).status_code == 409
    assert len(posts.sent) == 1


async def test_a_comment_is_released_when_storing_the_draft_fails(world, monkeypatch):  # noqa: F811
    released = []

    async def broken(*_args):
        raise RuntimeError("database down")

    async def caption(*_args, **_kwargs):
        return NOTES[0].caption

    async def release(key, _kind, _pipeline):
        released.append(key)

    monkeypatch.setattr(comment_drafts, "draft_comment", broken)
    monkeypatch.setattr(meta_client, "get_post_caption", caption)
    monkeypatch.setattr(meta_webhook, "_release_webhook_event", release)
    await meta_webhook.handle_comment(_comment("how?"), world.pipeline)
    assert len(released) == 2


async def test_an_unreadable_post_is_never_answered_twice(world, monkeypatch):  # noqa: F811
    claimed, drafted, caption = set(), [], [None]

    async def claim(key, _kind, _pipeline):
        new = key not in claimed
        claimed.add(key)
        return new

    async def draft(comment, _crm, seen):
        drafted.append((comment.text, seen))

    async def lookup(*_args, **_kwargs):
        return caption[0]

    monkeypatch.setattr(meta_webhook, "_claim_webhook_event", claim)
    monkeypatch.setattr(meta_webhook, "_CAPTION_RETRY_PAUSES_S", ())
    monkeypatch.setattr(comment_drafts, "draft_comment", draft)
    monkeypatch.setattr(meta_client, "get_post_caption", lookup)
    await meta_webhook.handle_comment(_comment("yes"), world.pipeline)
    caption[0] = "Do this and see whose name comes up. YES or NO?"
    await meta_webhook.handle_comment(_comment("yes"), world.pipeline)
    assert drafted == [("yes", None)] and world.sent == []


async def test_a_crash_while_posting_does_not_leave_the_draft_stuck(crm, monkeypatch):
    _model(monkeypatch, action="reply", reply="x", reason="")
    comment = _comment("how?")
    await comment_drafts.draft_comment(comment, crm, NOTES[0].caption)

    async def crash(*_args, **_kwargs):
        raise RuntimeError

    monkeypatch.setattr(meta_client, "reply_to_comment", crash)
    assert not (await comment_drafts.send_draft(crm, comment.comment_id, "x"))[0]
    assert len(await crm.list_comment_drafts("failed")) == 1
