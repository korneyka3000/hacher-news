"""Точка деплоя на FastAPI Cloud: FastAPI + aiogram в webhook-режиме.

Импорт модуля безопасен без env (движок/бот создаются в lifespan), поэтому
детект приложения и сборка на FastAPI Cloud не падают. Аутентичность апдейта
проверяется по заголовку `X-Telegram-Bot-Api-Secret-Token`, путь фиксированный.

Локальная проверка: `uvicorn hn_digest.bot.main:app` (нужны env, см. .env).
Прод: `fastapi deploy` (ASGI-приложение `app`).
"""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager

from aiogram.exceptions import TelegramAPIError
from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request

from ..config import Settings
from ..db import make_engine, make_sessionmaker
from ..logging_setup import get_logger, setup_logging
from ..pipeline import DigestError, run_reported
from .app import build_dispatcher, create_bot

log = get_logger(__name__)

WEBHOOK_PATH = "/tg/webhook"
DIGEST_PATH = "/internal/digest"


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    settings = Settings.from_env()
    settings.require_bot()
    if not settings.webhook_secret:
        raise SystemExit("Не задан WEBHOOK_SECRET (см. .env) — webhook небезопасен.")

    engine = make_engine(settings.database_url)
    bot = create_bot(settings.telegram_bot_token)
    dp = build_dispatcher(make_sessionmaker(engine), settings.telegram_chat_id)
    app.state.bot = bot
    app.state.dp = dp
    app.state.secret = settings.webhook_secret
    app.state.digest_secret = settings.digest_trigger_secret

    if settings.webhook_base_url:
        url = f"{settings.webhook_base_url}{WEBHOOK_PATH}"
        await bot.set_webhook(
            url,
            secret_token=settings.webhook_secret,
            # Приложение просыпается от входящих запросов: сбрасывать очередь при
            # старте — значит терять нажатия, которые его и разбудили.
            drop_pending_updates=False,
            allowed_updates=dp.resolve_used_update_types(),
        )
        log.info("Webhook установлен: %s", url)
    else:
        log.warning(
            "WEBHOOK_BASE_URL не задан — webhook не установлен. "
            "Задай его в env и передеплой (или вызови set_webhook вручную)."
        )
    try:
        yield
    finally:
        await bot.session.close()
        await engine.dispose()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


@app.post(DIGEST_PATH)
def trigger_digest(request: Request, authorization: str = Header(default="")) -> dict[str, str]:
    """Собирает сегодняшний выпуск по сигналу внешнего планировщика.

    Обычная `def`: FastAPI выполнит её в пуле потоков, и бот продолжит отвечать.
    Ответ уходит после завершения, поэтому на время прогона запрос активен и
    платформа не считает приложение простаивающим. Повторный вызов безопасен.
    """
    secret = request.app.state.digest_secret
    if not secret:
        raise HTTPException(status_code=503, detail="DIGEST_TRIGGER_SECRET is not set")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(status_code=403, detail="bad token")
    try:
        published = run_reported()
    except DigestError:
        # Подробности — в логе и в Telegram; 500 говорит планировщику о сбое.
        raise HTTPException(status_code=500, detail="digest failed") from None
    return {"status": "published" if published else "skipped"}


@app.post(WEBHOOK_PATH)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    if x_telegram_bot_api_secret_token != request.app.state.secret:
        raise HTTPException(status_code=403, detail="bad secret token")
    bot = request.app.state.bot
    update = Update.model_validate(await request.json(), context={"bot": bot})
    try:
        await request.app.state.dp.feed_update(bot, update)
    except TelegramAPIError as exc:
        # Отказ Telegram (бота заблокировали, нажатие устарело) повтором не лечится,
        # а при ответе не 200 Telegram слал бы этот апдейт снова и снова.
        # Сбой БД сюда не попадает: он даёт 500, и повтор доставки как раз поможет.
        log.warning("Telegram отклонил ответ: %s", exc)
    return {"ok": True}
