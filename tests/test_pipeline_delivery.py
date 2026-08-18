"""Тесты доставки: ретраи записи в БД и решение «слать уведомление или алерт»."""

from __future__ import annotations

from datetime import date
from typing import cast

import pytest

from hn_digest import pipeline
from hn_digest.config import Settings
from hn_digest.models import CuratedItem
from hn_digest.spool import DigestSpool

DAY = date(2026, 8, 18)


def _item(i: int = 1) -> CuratedItem:
    return CuratedItem(
        id=str(i), title_ru=f"Заголовок {i}", summary="s", verdict="v", why="w", tag="t"
    )


class _Settings:
    """Минимальный стенд вместо Settings (без .env и сети)."""

    def __init__(self, tmp_path):
        self.database_url = "postgresql://stub/db"
        self.telegram_bot_token = "TOK"
        self.telegram_chat_id = "CHAT"
        self.bot_allowed_user_ids = frozenset({1})
        self.seen_path = tmp_path / "seen.json"
        self.seen_ttl_days = 30
        self.enrich_top_n = 0

    def require_telegram(self) -> None:
        pass


def _settings(tmp_path) -> Settings:
    """Стенд под видом Settings — нужен только для статической проверки типов."""
    return cast(Settings, _Settings(tmp_path))


# ── ретраи записи ────────────────────────────────────────────────────────
def test_persist_retries_then_succeeds(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)

    def flaky(settings, items, digest_date):
        calls.append(digest_date)
        if len(calls) < 3:
            raise TimeoutError("neon is cold")

    monkeypatch.setattr(pipeline, "_write_digest", flaky)
    assert pipeline._persist_digest(_settings(tmp_path), [_item()], DAY) is True
    assert len(calls) == 3


def test_persist_returns_false_when_all_attempts_fail(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        pipeline,
        "_write_digest",
        lambda *a: (calls.append(1), (_ for _ in ()).throw(TimeoutError()))[0],
    )
    assert pipeline._persist_digest(_settings(tmp_path), [_item()], DAY) is False
    assert len(calls) == pipeline.PERSIST_ATTEMPTS


def test_persist_skips_without_database_url(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "_write_digest", lambda *a: pytest.fail("не должно вызываться"))
    settings = _settings(tmp_path)
    settings.database_url = ""
    assert pipeline._persist_digest(settings, [_item()], DAY) is False


# ── дозалив спула ────────────────────────────────────────────────────────
def test_flush_pending_uploads_and_clears(tmp_path, monkeypatch):
    spool = DigestSpool(tmp_path)
    spool.save([_item(1)], date(2026, 8, 17))
    monkeypatch.setattr(pipeline, "_persist_digest", lambda *a: True)
    pipeline._flush_pending(_settings(tmp_path), spool)
    assert spool.load_all() == []


def test_flush_pending_keeps_spool_on_failure(tmp_path, monkeypatch):
    spool = DigestSpool(tmp_path)
    spool.save([_item(1)], date(2026, 8, 17))
    monkeypatch.setattr(pipeline, "_persist_digest", lambda *a: False)
    pipeline._flush_pending(_settings(tmp_path), spool)
    assert len(spool.load_all()) == 1


# ── решение о доставке в run() ───────────────────────────────────────────
@pytest.fixture
def stub_run(tmp_path, monkeypatch):
    """Обрезает всё до курации, чтобы проверять только блок доставки."""
    settings = _settings(tmp_path)
    monkeypatch.setattr(pipeline.Settings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(pipeline, "fetch_candidates", lambda s: [])
    monkeypatch.setattr(pipeline, "enrich_links", lambda *a: None)
    monkeypatch.setattr(pipeline, "curate", lambda *a: [_item(1), _item(2)])
    monkeypatch.setattr(pipeline.SeenStore, "filter_new", lambda self, c: [])
    monkeypatch.setattr(pipeline.SeenStore, "mark_sent", lambda self, i: None)
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    return settings, tmp_path


def test_run_notifies_when_persisted(stub_run, monkeypatch):
    _settings, tmp_path = stub_run
    events = []
    monkeypatch.setattr(pipeline, "_persist_digest", lambda *a: True)
    monkeypatch.setattr(pipeline, "_notify_subscribers", lambda *a: events.append("notify"))
    monkeypatch.setattr(pipeline, "_alert_db_down", lambda *a: events.append("alert"))

    pipeline.run()

    assert events == ["notify"]
    assert DigestSpool(tmp_path).load_all() == []  # спул очищен


def test_run_alerts_and_keeps_spool_when_db_down(stub_run, monkeypatch):
    _settings, tmp_path = stub_run
    events = []
    monkeypatch.setattr(pipeline, "_persist_digest", lambda *a: False)
    monkeypatch.setattr(
        pipeline, "_notify_subscribers", lambda *a: pytest.fail("уведомление слать нельзя")
    )
    monkeypatch.setattr(pipeline, "_alert_db_down", lambda *a: events.append("alert"))

    pipeline.run()

    assert events == ["alert"]
    pending = DigestSpool(tmp_path).load_all()
    assert len(pending) == 1 and len(pending[0][1]) == 2  # контент сохранён


def test_run_does_nothing_when_empty(stub_run, monkeypatch):
    _settings, tmp_path = stub_run
    monkeypatch.setattr(pipeline, "curate", lambda *a: [])
    monkeypatch.setattr(pipeline, "_notify_subscribers", lambda *a: pytest.fail("нечего слать"))
    monkeypatch.setattr(pipeline, "_alert_db_down", lambda *a: pytest.fail("нечего алертить"))

    pipeline.run()

    assert DigestSpool(tmp_path).load_all() == []
