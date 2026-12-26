"""Сборка Bot и Dispatcher (общая для webhook-прода и polling-разработки)."""

from __future__ import annotations

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .handlers import router
from .middleware import DbSessionMiddleware


def create_bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


def build_dispatcher(
    sessionmaker: async_sessionmaker[AsyncSession], owner_chat_id: str
) -> Dispatcher:
    # Именованный аргумент Dispatcher приходит в хендлеры параметром с тем же именем.
    dp = Dispatcher(owner_chat_id=owner_chat_id)
    for observer in (dp.message, dp.callback_query):
        observer.middleware(DbSessionMiddleware(sessionmaker))
    dp.include_router(router)
    return dp
