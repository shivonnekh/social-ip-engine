"""meta_client.get_ig_username: read-only IGSID -> @username, "" on any failure."""

from __future__ import annotations

import httpx
import pytest

from src.channels import meta_client

RIA_IG = "17841450970892002"


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _fake_client(result, seen):
    class _C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            seen.append((url, params))
            if isinstance(result, Exception):
                raise result
            return result
    return _C


@pytest.fixture
def ria_token(monkeypatch):
    monkeypatch.setenv("FB_PAGE_ACCESS_TOKEN_RIABIZ_EN", "tok")
    monkeypatch.setenv("IG_USER_ID_RIA", RIA_IG)


@pytest.mark.asyncio
async def test_returns_username_using_the_accounts_own_token(monkeypatch, ria_token):
    seen = []
    monkeypatch.setattr(meta_client.httpx, "AsyncClient",
                        _fake_client(_Resp(200, {"username": "shiv", "id": "555"}), seen))
    assert await meta_client.get_ig_username("555", account_id=RIA_IG) == "shiv"
    url, params = seen[0]
    assert url.startswith("https://graph.facebook.com/") and url.endswith("/555")
    assert params == {"fields": "username", "access_token": "tok"}


@pytest.mark.parametrize("result", [
    _Resp(400, {"error": {"message": "no"}}),
    _Resp(200, ValueError("not json")),
    _Resp(200, {"id": "555"}),
    httpx.ConnectError("down"),
])
@pytest.mark.asyncio
async def test_any_failure_is_empty(monkeypatch, ria_token, result):
    monkeypatch.setattr(meta_client.httpx, "AsyncClient", _fake_client(result, []))
    assert await meta_client.get_ig_username("555", account_id=RIA_IG) == ""


@pytest.mark.asyncio
async def test_no_token_is_empty_without_a_call(monkeypatch):
    for var in ("FB_PAGE_ACCESS_TOKEN_RIABIZ_EN", "IG_PAGE_ACCESS_TOKEN", "META_PAGE_ACCESS_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    seen = []
    monkeypatch.setattr(meta_client.httpx, "AsyncClient", _fake_client(_Resp(200, {}), seen))
    assert await meta_client.get_ig_username("555", account_id=RIA_IG) == ""
    assert seen == []
