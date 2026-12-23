"""Dock alert for Instagram DMs: content, off switch, failure safety, secret URL."""

from __future__ import annotations

import logging

import httpx
import pytest

from src.channels import dock_notify as dn
from src.channels import feedback_collector as fc

URL = "https://dock.bobwork.ai/open-apis/bot/v2/hook/s3cret"


def _fake_dock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(dn.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_text_has_what_a_teammate_needs_and_cannot_tag_people():
    text = dn.build_text(summary="Left a number", kind="Other", message="@all +852 9123 4567", sender="@owner (ig_1)")
    assert "+852 9123 4567" in text and "owner (ig_1)" in text and "@all" not in text


@pytest.mark.asyncio
async def test_off_without_a_webhook(monkeypatch):
    monkeypatch.delenv(dn.WEBHOOK_ENV, raising=False)
    _fake_dock(monkeypatch, lambda _r: pytest.fail("must not send"))
    assert await dn.notify("x") is False


@pytest.mark.asyncio
async def test_only_dock_ever_gets_customer_data(monkeypatch):
    monkeypatch.setenv(dn.WEBHOOK_ENV, "https://dock.bobwork.ai.evil.test/hook")
    _fake_dock(monkeypatch, lambda _r: pytest.fail("must not send"))
    assert await dn.notify("x") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,ok", [(200, {"code": 0}, True), (200, {"code": 9}, False), (500, {}, False)])
async def test_reports_what_dock_answered(monkeypatch, status, body, ok):
    monkeypatch.setenv(dn.WEBHOOK_ENV, URL)
    _fake_dock(monkeypatch, lambda _r: httpx.Response(status, json=body))
    assert await dn.notify("hi") is ok


@pytest.mark.asyncio
async def test_a_dead_dock_still_saves_the_row(monkeypatch):
    def down(_r):
        raise httpx.ConnectError("down")

    async def no_feedback(*_a, **_k):
        return None

    async def label(*_a, **_k):
        return "owner"

    rows = []

    async def record(*args):
        rows.append(args)

    monkeypatch.setenv(dn.WEBHOOK_ENV, URL)
    _fake_dock(monkeypatch, down)
    monkeypatch.setattr(fc, "classify", no_feedback)
    monkeypatch.setattr(fc, "_sender_label", label)
    monkeypatch.setattr(fc, "record", record)
    config = type("C", (), {"model": "m", "notion_db_id": "db", "ig_account_id": "1"})()
    await fc._capture(None, config, "ig_1", "+852 9123 4567", (), "2026-12-23T00:00:00Z")
    assert len(rows) == 1


def test_webhook_url_is_masked_in_logs():
    from src import web
    record = logging.LogRecord("httpx", logging.INFO, "f", 1, "HTTP Request: POST %s", (URL,), None)
    web._RedactTokens().filter(record)
    assert "s3cret" not in record.getMessage()
