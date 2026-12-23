"""Dock alert for Instagram DMs: content, off switch, failure safety, secret URL."""

from __future__ import annotations

import logging

import httpx
import pytest

from src.channels import dock_notify as dn

URL = "https://dock.bobwork.ai/open-apis/bot/v2/hook/s3cret"


def _fake_dock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(dn.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_text_has_what_a_teammate_needs_and_cannot_tag_people():
    text = dn.build_text(headline="Wants a page @all", kind="Question", brief="WhatsApp: +85291234567", sender="@owner (ig_1)", link="https://notion.so/x")
    assert "Full chat: https://notion.so/x" in text and "WhatsApp: +85291234567" in text and "owner (ig_1)" in text and "@all" not in text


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
async def test_a_dead_dock_never_raises(monkeypatch):
    def down(_r):
        raise httpx.ConnectError("down")

    monkeypatch.setenv(dn.WEBHOOK_ENV, URL)
    _fake_dock(monkeypatch, down)
    assert await dn.notify("hi") is False


def test_webhook_url_is_masked_in_logs():
    from src import web
    record = logging.LogRecord("httpx", logging.INFO, "f", 1, "HTTP Request: POST %s", (URL,), None)
    web._RedactTokens().filter(record)
    assert "s3cret" not in record.getMessage()
