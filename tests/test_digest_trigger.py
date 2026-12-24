"""Тесты `POST /internal/digest`: доступ и коды ответа."""

from __future__ import annotations

import httpx
import pytest

from hn_digest.bot import main as bot_main
from hn_digest.pipeline import DigestError

AUTH = {"Authorization": "Bearer s3cret"}


async def _post(headers: dict[str, str] | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=bot_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(bot_main.DIGEST_PATH, headers=headers)


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(bot_main.app.state, "digest_secret", "s3cret", raising=False)
    monkeypatch.setattr(bot_main, "run_reported", lambda: pytest.fail("запуск без доступа"))


@pytest.mark.parametrize("headers", [None, {"Authorization": "Bearer nope"}])
async def test_rejects_without_secret(headers):
    assert (await _post(headers)).status_code == 403


async def test_disabled_when_secret_not_configured(monkeypatch):
    monkeypatch.setattr(bot_main.app.state, "digest_secret", "")
    assert (await _post({"Authorization": "Bearer "})).status_code == 503


@pytest.mark.parametrize(("published", "status"), [(True, "published"), (False, "skipped")])
async def test_reports_outcome(monkeypatch, published, status):
    monkeypatch.setattr(bot_main, "run_reported", lambda: published)
    response = await _post(AUTH)
    assert response.status_code == 200
    assert response.json() == {"status": status}


async def test_failure_is_500(monkeypatch):
    def fail():
        raise DigestError("x")

    monkeypatch.setattr(bot_main, "run_reported", fail)
    assert (await _post(AUTH)).status_code == 500
