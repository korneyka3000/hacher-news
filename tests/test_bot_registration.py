"""Тесты регистрации: /start, /stop, deep-link и ответ webhook на отказ Telegram."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, MessageEntity, Update, User

from hn_digest.bot import handlers
from hn_digest.bot import main as bot_main

BOT = Bot("1:TEST")


@pytest.fixture(scope="module")
def dispatcher():
    dp = Dispatcher()
    dp.include_router(handlers.router)
    yield dp
    dp.sub_routers.clear()
    handlers.router._parent_router = None


@pytest.fixture
def calls(monkeypatch):
    log: list[tuple] = []

    def fake(name):
        async def call(session, *args):
            log.append((name, *args))

        return call

    for name in ("add_user", "subscribe", "unsubscribe", "latest_date", "daily_spend"):
        monkeypatch.setattr(handlers.repo, name, fake(name))

    async def answer(self, text, **kwargs):
        log.append(("answer", text))

    monkeypatch.setattr(Message, "answer", answer)
    return log


async def _send(dp: Dispatcher, text: str, chat_type: str = "private", owner: str = "") -> None:
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=7, type=chat_type),
        from_user=User(id=7, is_bot=False, first_name="A"),
        text=text,
        entities=[MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))],
    )
    await dp.feed_update(
        BOT, Update(update_id=1, message=message), session=None, owner_chat_id=owner
    )


async def test_start_subscribes(dispatcher, calls):
    await _send(dispatcher, "/start")
    assert calls == [("subscribe", 7), ("answer", handlers._WELCOME)]


async def test_notification_link_does_not_undo_stop(dispatcher, calls):
    await _send(dispatcher, "/start latest")
    assert calls[0] == ("add_user", 7)
    assert "subscribe" not in [c[0] for c in calls]


async def test_stop_unsubscribes(dispatcher, calls):
    await _send(dispatcher, "/stop")
    assert calls == [("unsubscribe", [7]), ("answer", handlers._GOODBYE)]


async def test_menu_does_not_subscribe(dispatcher, calls):
    await _send(dispatcher, "/menu")
    assert calls == [("answer", handlers._MENU_TEXT)]


async def test_stats_are_for_the_owner_only(dispatcher, calls, monkeypatch):
    async def daily_spend(session):
        return []

    monkeypatch.setattr(handlers.repo, "daily_spend", daily_spend)
    await _send(dispatcher, "/stats", owner="8")
    await _send(dispatcher, "/stats", owner="")  # TELEGRAM_CHAT_ID не задан
    assert calls == []
    await _send(dispatcher, "/stats", owner="7")
    assert [c[0] for c in calls] == ["answer"]


async def test_groups_are_ignored(dispatcher, calls):
    await _send(dispatcher, "/start", chat_type="group")
    assert calls == []


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (TelegramForbiddenError(SendMessage(chat_id=1, text="x"), "bot was blocked"), 200),
        (TimeoutError("neon is cold"), 500),
    ],
)
async def test_only_retryable_failures_ask_telegram_to_retry(monkeypatch, exc, status):
    async def feed_update(bot, update):
        raise exc

    state = bot_main.app.state
    monkeypatch.setattr(state, "secret", "s", raising=False)
    monkeypatch.setattr(state, "bot", BOT, raising=False)
    monkeypatch.setattr(state, "dp", SimpleNamespace(feed_update=feed_update), raising=False)
    transport = httpx.ASGITransport(app=bot_main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            bot_main.WEBHOOK_PATH,
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "s"},
        )
    assert response.status_code == status
