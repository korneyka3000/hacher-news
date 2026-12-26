"""Оркестрация: сбор → антидубли → курация → запись в БД → уведомление.

Выпуск собирает сервер по внешнему сигналу (см. bot/main.py), и сигнал может прийти
повторно. Поэтому прогон идемпотентен: день захватывается в `digest_runs`, готовый
выпуск лежит в `posts`, и повтор продолжает с незавершённого шага.

При любом падении шлёт уведомление в Telegram (если возможно).
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .curation import curate
from .formatting import build_messages, build_notification
from .logging_setup import get_logger, setup_logging
from .models import CuratedItem
from .pricing import Usage
from .sources import enrich_links, fetch_candidates
from .telegram import TelegramClient, TelegramError

log = get_logger(__name__)

DB_ATTEMPTS = 3
DB_BACKOFF = (5, 15)  # паузы между попытками обращения к БД, сек

# Заметно дольше обычного прогона (около минуты), но короче 15 минут между
# сигналами: второй должен подхватить выпуск, если процесс умер на середине.
CLAIM_LEASE = timedelta(minutes=12)

# Отметки о доставке пишем раз в столько сообщений: столько же человек в худшем
# случае получат повтор, если процесс умрёт посреди рассылки.
NOTIFY_BATCH = 25
MAX_RETRY_AFTER = 60  # сек; дольше не ждём, оставляем повторному сигналу

T = TypeVar("T")


class DigestError(Exception):
    """Выпуск не удался; о причине уже сообщено в лог и в Telegram."""


def run() -> bool:
    """Выпускает сегодняшний дайджест. False — выпуск уже готов или собирается сейчас."""
    settings = Settings.from_env()
    settings.require_telegram()
    settings.require_database()
    today = date.today()

    if not _claim(settings, today):
        log.info("Выпуск за %s уже готов или собирается — выхожу.", today)
        return False
    try:
        # Выпуск мог сохраниться в прошлый раз, а уведомление — не уйти.
        items = _load_items(settings, today)
        if not items:
            items = _collect(settings, today, lambda usage: _save_usage(settings, usage, today))
            if items:
                _save_items(settings, items, today)
        if items:
            # Вместо стены текста — короткий пинг со ссылкой в карточки бота.
            _notify_subscribers(settings, items, today)
        _finish(settings, today)
    except BaseException:
        _release(settings, today)
        raise
    return True


def preview() -> None:
    """Сухой прогон: печатает дайджест, ничего не пишет в БД и не отправляет."""
    settings = Settings.from_env()
    settings.require_database()
    items = _collect(settings, date.today())
    messages = build_messages(items)
    print("\n\n===== DRY RUN (в Telegram не отправлено) =====\n")
    print("\n\n----- следующее сообщение -----\n\n".join(messages))
    print(f"\n[dry-run] сообщений: {len(messages)}, историй к отправке: {len(items)}")


def _collect(
    settings: Settings, today: date, on_usage: Callable[[list[Usage]], None] | None = None
) -> list[CuratedItem]:
    """Сбор и курация. Антидубли читаем первыми: без БД токены тратить незачем."""
    seen = _load_seen(settings, today)
    candidates = fetch_candidates(settings)
    fresh = [s for s in candidates if s.id not in seen]
    # Обогащаем ТОЛЬКО свежие истории — не тратим сеть на будущие дубли.
    enrich_links(fresh, settings.enrich_top_n)
    items = curate(fresh, settings, on_usage=on_usage)
    log.info("Итог: кандидатов=%s, свежих=%s, отобрано=%s", len(candidates), len(fresh), len(items))
    return items


def _notify_subscribers(settings: Settings, items: list[CuratedItem], digest_date: date) -> None:
    """Шлёт подписчикам короткое уведомление с кнопкой «Открыть» в бот.

    Отметки о доставке пишутся в БД пачками, поэтому повторный сигнал дошлёт
    только тем, кто выпуск ещё не получил.
    """
    user_ids = _load_recipients(settings, digest_date)
    if not user_ids:
        log.info("Уведомлять некого.")
        return
    client = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    # Без username не собрать deep-link. Ошибку пробрасываем: повторный сигнал
    # возьмёт готовый выпуск из БД и попробует только разослать.
    username = client.get_username()
    text, markup = build_notification(digest_date, items, username)

    delivered = failed = 0
    for start in range(0, len(user_ids), NOTIFY_BATCH):
        done: list[int] = []
        gone: list[int] = []
        for uid in user_ids[start : start + NOTIFY_BATCH]:
            try:
                _send_waiting(client, text, uid, markup)
                done.append(uid)
            except Exception as exc:  # noqa: BLE001 — один получатель не мешает остальным
                if isinstance(exc, TelegramError) and exc.unreachable:
                    gone.append(uid)
                    continue
                log.warning("Уведомление одному из получателей не доставлено: %s", exc)
                if not (isinstance(exc, TelegramError) and exc.permanent):
                    failed += 1
        _save_delivery(settings, done, gone, digest_date)
        delivered += len(done)
        if gone:
            log.info("Отписаны недоступные получатели: %d.", len(gone))
    log.info("Уведомлений доставлено: %s/%s", delivered, len(user_ids))
    if failed:
        # Сбой временный: день останется незавершённым, повторный сигнал дошлёт.
        raise RuntimeError(f"Уведомления не доставлены: {failed} из {len(user_ids)}")


def _send_waiting(client: TelegramClient, text: str, uid: int, markup: dict) -> None:
    """Отправляет сообщение; при 429 один раз ждёт, сколько просит Telegram."""
    try:
        client.send(text, chat_id=uid, reply_markup=markup)
    except TelegramError as exc:
        if exc.code != 429 or exc.retry_after > MAX_RETRY_AFTER:
            raise
        time.sleep(exc.retry_after)
        client.send(text, chat_id=uid, reply_markup=markup)


def _with_session(settings: Settings, op: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Выполняет `op` в одной транзакции на свежем движке. Исключения пробрасывает."""
    from .db import make_engine, make_sessionmaker

    async def _run() -> T:
        engine = make_engine(settings.database_url)
        try:
            async with make_sessionmaker(engine)() as session, session.begin():
                return await op(session)
        finally:
            await engine.dispose()

    return asyncio.run(_run())


def _with_db_retries(what: str, fn: Callable[[], T]) -> T:
    """Ретраит обращение к БД; после последней попытки пробрасывает исключение.

    Ретраи нужны из-за scale-to-zero у Neon: холодный компьют может не успеть
    проснуться к первой попытке (именно так был потерян выпуск 2026-08-18).
    """
    for attempt in range(1, DB_ATTEMPTS + 1):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            last = attempt == DB_ATTEMPTS
            log.warning(
                "%s: попытка %d/%d не удалась%s",
                what,
                attempt,
                DB_ATTEMPTS,
                "." if last else " — повторю.",
                exc_info=last,
            )
            if last:
                raise
            time.sleep(DB_BACKOFF[attempt - 1])
    raise AssertionError("unreachable")


def _in_db(settings: Settings, what: str, op: Callable[[AsyncSession], Awaitable[T]]) -> T:
    return _with_db_retries(what, lambda: _with_session(settings, op))


def _claim(settings: Settings, today: date) -> bool:
    from .db import repo

    return _in_db(settings, "Захват выпуска", lambda s: repo.claim_run(s, today, CLAIM_LEASE))


def _finish(settings: Settings, today: date) -> None:
    from .db import repo

    _in_db(settings, "Завершение выпуска", lambda s: repo.finish_run(s, today))


def _release(settings: Settings, today: date) -> None:
    """Снимает захват после сбоя. Не вышло — он сам истечёт через CLAIM_LEASE."""
    from .db import repo

    try:
        _with_session(settings, lambda s: repo.release_run(s, today))
    except Exception:  # noqa: BLE001 — не заслоняем исходную ошибку
        log.warning("Не удалось снять захват выпуска за %s.", today, exc_info=True)


def _load_seen(settings: Settings, today: date) -> set[str]:
    """hn_id историй, опубликованных за последние SEEN_TTL_DAYS дней."""
    from .db import repo

    since = today - timedelta(days=settings.seen_ttl_days)
    return _in_db(settings, "Чтение антидублей", lambda s: repo.hn_ids_since(s, since))


def _load_items(settings: Settings, today: date) -> list[CuratedItem]:
    from .db import repo

    return _in_db(settings, "Чтение выпуска", lambda s: repo.load_digest(s, today))


def _save_items(settings: Settings, items: list[CuratedItem], today: date) -> None:
    from .db import repo

    _in_db(settings, "Запись выпуска", lambda s: repo.insert_digest(s, items, today))
    log.info("В БД сохранён выпуск за %s: %d историй.", today, len(items))


def _save_usage(settings: Settings, usage: list[Usage], today: date) -> None:
    """Пишет расход. Статистика не стоит выпуска, поэтому сбой здесь только логируется."""
    from .db import repo

    try:
        _in_db(settings, "Запись расхода", lambda s: repo.add_usage(s, today, usage))
    except Exception:  # noqa: BLE001
        log.warning("Расход за %s не сохранён.", today)


def _load_recipients(settings: Settings, today: date) -> list[int]:
    from .db import repo

    return _in_db(settings, "Чтение подписчиков", lambda s: repo.users_to_notify(s, today))


def _save_delivery(settings: Settings, done: list[int], gone: list[int], today: date) -> None:
    from .db import repo

    async def op(session: AsyncSession) -> None:
        if done:
            await repo.mark_notified(session, done, today)
        if gone:
            await repo.unsubscribe(session, gone)

    if done or gone:
        _in_db(settings, "Отметки о доставке", op)


def health_check() -> bool:
    """Локальная самопроверка окружения (без сети/HN/отправки). True = всё ок."""
    ok = True

    def check(name: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        print(f"{'✅' if passed else '❌'} {name}" + (f" — {detail}" if detail else ""))
        ok = ok and passed

    settings = Settings.from_env()

    has_tg = bool(settings.telegram_bot_token and settings.telegram_chat_id)
    check("Telegram-креды", has_tg, "заданы" if has_tg else "не заданы (см. .env)")

    has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    check("Ключ Claude API", has_key, "задан" if has_key else "нет ANTHROPIC_API_KEY (см. .env)")
    has_db = bool(settings.database_url)
    check("База данных", has_db, "задана" if has_db else "нет DATABASE_URL (см. .env)")

    print("\nИтог:", "готово к работе ✅" if ok else "есть проблемы ❌")
    return ok


def _notify_failure(exc: BaseException) -> None:
    """Пытается сообщить о падении в Telegram (best-effort)."""
    try:
        settings = Settings.from_env()
        if not settings.telegram_bot_token or not settings.telegram_chat_id:
            return
        client = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        client.send_error(f"⚠️ HN дайджест упал:\n{type(exc).__name__}: {exc}")
    except Exception as notify_exc:  # noqa: BLE001
        log.error("Уведомление о падении не отправлено: %s", notify_exc)


def run_reported() -> bool:
    """`run()`, который о любом сбое пишет в лог и в Telegram, а наружу даёт DigestError."""
    log.info("=== HN Digest старт ===")
    try:
        published = run()
    except SystemExit as exc:
        # SystemExit несёт понятное сообщение об ошибке конфигурации/окружения.
        # Наружу его не выпускаем: внутри веб-сервера он остановил бы процесс.
        log.error("%s", exc)
        _notify_failure(RuntimeError(str(exc.code)))
        raise DigestError(str(exc.code)) from None
    except Exception as exc:  # noqa: BLE001
        log.error("Непойманная ошибка:\n%s", traceback.format_exc())
        _notify_failure(exc)
        raise DigestError(type(exc).__name__) from exc
    log.info("=== HN Digest готово ===")
    return published


def main() -> None:
    setup_logging()
    if "--health" in sys.argv:
        sys.exit(0 if health_check() else 1)
    if "--dry-run" in sys.argv:
        preview()
        return
    try:
        run_reported()
    except DigestError:
        sys.exit(1)
