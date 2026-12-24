"""Тесты прогона: идемпотентность, порядок шагов, ретраи БД и сообщения о сбоях."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import cast

import pytest

from hn_digest import pipeline
from hn_digest.config import Settings
from hn_digest.models import CuratedItem, Story

SETTINGS = cast(
    Settings,
    SimpleNamespace(
        database_url="postgresql://stub/db",
        telegram_bot_token="TOK",
        telegram_chat_id="CHAT",
        bot_allowed_user_ids=frozenset({1}),
        seen_ttl_days=30,
        enrich_top_n=0,
        require_telegram=lambda: None,
        require_database=lambda: None,
    ),
)


def _item(i: int) -> CuratedItem:
    return CuratedItem(id=str(i), title_ru=f"T{i}", summary="", verdict="", why="", tag="")


def _story(i: int) -> Story:
    return Story(
        id=str(i),
        title=f"S{i}",
        url="",
        hn_url="",
        points=1,
        num_comments=0,
        author="",
        is_show_hn=False,
        text="",
    )


@pytest.fixture
def steps(monkeypatch):
    """Подменяет все внешние шаги; возвращает журнал их вызовов."""
    log: list[str] = []

    def step(name, result=None):
        def fake(*args):
            log.append(name)
            return result

        monkeypatch.setattr(pipeline, name, fake)

    monkeypatch.setattr(pipeline.Settings, "from_env", classmethod(lambda cls: SETTINGS))
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)
    step("_claim", True)
    step("_load_items", [])
    step("_load_seen", set())
    step("fetch_candidates", [_story(1), _story(2)])
    step("enrich_links")
    step("curate", [_item(1)])
    step("_save_items")
    step("_notify_subscribers")
    step("_finish")
    step("_release")
    step("_notify_failure")
    return log


def _fail(monkeypatch, name: str, exc: BaseException) -> None:
    def boom(*args):
        raise exc

    monkeypatch.setattr(pipeline, name, boom)


def test_full_run_order(steps):
    assert pipeline.run() is True
    assert steps == [
        "_claim",
        "_load_items",
        "_load_seen",
        "fetch_candidates",
        "enrich_links",
        "curate",
        "_save_items",
        "_notify_subscribers",
        "_finish",
    ]


def test_repeated_signal_does_nothing(steps, monkeypatch):
    monkeypatch.setattr(pipeline, "_claim", lambda *a: False)
    assert pipeline.run() is False
    assert steps == []


def test_retry_after_save_only_notifies(steps, monkeypatch):
    # Прошлая попытка сохранила выпуск, но не разослала: токены второй раз не тратим.
    monkeypatch.setattr(pipeline, "_load_items", lambda *a: [_item(1)])
    assert pipeline.run() is True
    assert steps == ["_claim", "_notify_subscribers", "_finish"]


def test_empty_selection_finishes_the_day_silently(steps, monkeypatch):
    monkeypatch.setattr(pipeline, "curate", lambda *a: [])
    assert pipeline.run() is True
    assert "_notify_subscribers" not in steps
    assert steps[-1] == "_finish"


@pytest.mark.parametrize("step", ["_load_seen", "curate", "_save_items", "_notify_subscribers"])
def test_failure_releases_the_day(steps, monkeypatch, step):
    _fail(monkeypatch, step, SystemExit("сбой"))
    with pytest.raises(SystemExit):
        pipeline.run()
    assert steps[-1] == "_release"
    assert "_finish" not in steps


def test_no_tokens_spent_when_history_unavailable(steps, monkeypatch):
    _fail(monkeypatch, "_load_seen", TimeoutError("neon is down"))
    with pytest.raises(TimeoutError):
        pipeline.run()
    assert "curate" not in steps


def test_only_unpublished_stories_are_curated(steps, monkeypatch):
    curated: list[Story] = []
    monkeypatch.setattr(pipeline, "_load_seen", lambda *a: {"1"})
    monkeypatch.setattr(pipeline, "curate", lambda c, s: curated.extend(c) or [])
    pipeline.run()
    assert [s.id for s in curated] == ["2"]


def test_preview_changes_nothing(steps, capsys):
    pipeline.preview()
    assert "T1" in capsys.readouterr().out
    assert not {"_claim", "_save_items", "_notify_subscribers", "_finish"} & set(steps)


@pytest.mark.parametrize("exc", [SystemExit("нет ключа"), TimeoutError("x")])
def test_run_reported_alerts_and_never_leaks_system_exit(steps, monkeypatch, exc):
    _fail(monkeypatch, "curate", exc)
    with pytest.raises(pipeline.DigestError):
        pipeline.run_reported()
    assert steps[-1] == "_notify_failure"


def test_db_retries_then_succeeds(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)

    def flaky() -> str:
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("neon is cold")
        return "ok"

    assert pipeline._with_db_retries("x", flaky) == "ok"


def test_db_retries_give_up(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(pipeline.time, "sleep", lambda s: None)

    def down() -> None:
        calls.append(1)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        pipeline._with_db_retries("x", down)
    assert len(calls) == pipeline.DB_ATTEMPTS


def test_notification_failure_for_one_user_does_not_stop_others(monkeypatch):
    sent: list[int] = []

    class Client:
        def __init__(self, *a): ...

        def get_username(self) -> str:
            return "Bot"

        def send(self, text, *, chat_id, reply_markup):
            if chat_id == 1:
                raise RuntimeError("blocked")
            sent.append(chat_id)

    settings = cast(
        Settings,
        SimpleNamespace(
            telegram_bot_token="T", telegram_chat_id="C", bot_allowed_user_ids=frozenset({1, 2})
        ),
    )
    monkeypatch.setattr(pipeline, "TelegramClient", Client)
    pipeline._notify_subscribers(settings, [_item(1)], date(2026, 12, 24))
    assert sent == [2]
