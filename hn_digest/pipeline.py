"""Оркестрация: сбор → антидубли → курация → форматирование → доставка.

При любом падении шлёт уведомление в Telegram (если возможно) и выходит с
ненулевым кодом, чтобы launchd зафиксировал ошибку в логах.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import traceback
from datetime import date, datetime

from .config import Settings
from .curation import curate
from .dedup import SeenStore
from .formatting import build_messages, build_notification
from .logging_setup import get_logger, setup_logging
from .models import CuratedItem
from .scheduling import is_within_window
from .sources import enrich_links, fetch_candidates
from .spool import DigestSpool
from .telegram import TelegramClient

log = get_logger(__name__)

PERSIST_ATTEMPTS = 3
PERSIST_BACKOFF = (5, 15)  # паузы между попытками записи в БД, сек


def run(dry_run: bool = False, scheduled: bool = False) -> None:
    settings = Settings.from_env()

    # В плановом режиме (--scheduled из launchd) пропускаем поздний запуск:
    # если Mac спал и проснулся сильно позже цели — выжимка уже неактуальна.
    if scheduled and not is_within_window(
        datetime.now(),
        settings.schedule_hour,
        settings.schedule_minute,
        settings.run_window_minutes,
    ):
        log.info(
            "Пропуск: запуск позже окна (%02d:%02d + %d мин) — вероятно, машина спала. "
            "Ничего не отправляю.",
            settings.schedule_hour,
            settings.schedule_minute,
            settings.run_window_minutes,
        )
        return

    seen = SeenStore(settings.seen_path, settings.seen_ttl_days)

    candidates = fetch_candidates(settings)
    fresh = seen.filter_new(candidates)
    # Обогащаем ТОЛЬКО свежие истории — не тратим сеть на будущие дубли.
    enrich_links(fresh, settings.enrich_top_n)
    items = curate(fresh, settings)
    messages = build_messages(items)
    log.info(
        "Итог: кандидатов=%s, свежих=%s, отобрано=%s, сообщений=%s",
        len(candidates),
        len(fresh),
        len(items),
        len(messages),
    )

    if dry_run:
        print("\n\n===== DRY RUN (в Telegram не отправлено) =====\n")
        print("\n\n----- следующее сообщение -----\n\n".join(messages))
        print(f"\n[dry-run] сообщений: {len(messages)}, историй к отправке: {len(items)}")
        return

    settings.require_telegram()
    if not items:
        log.info("Ничего не отобрано — сохранять и уведомлять нечего.")
        return

    today = date.today()
    spool = DigestSpool(settings.seen_path.parent)
    # Сперва дозаливаем то, что зависло с прошлых запусков.
    _flush_pending(settings, spool)
    # Страховка: платный контент ложится на диск ДО попытки записи в БД.
    spool.save(items, today)

    persisted = _persist_digest(settings, items, today)
    # Помечаем обработанным в любом случае: контент уже в спуле, повторно не курируем.
    seen.mark_sent(items)

    if persisted:
        spool.discard(today)
        # Вместо стены текста — короткий пинг со ссылкой в карточки бота.
        _notify_subscribers(settings, items)
    else:
        # Открывать в боте нечего — вместо кнопки шлём алерт.
        _alert_db_down(settings, items, today)


def _notify_subscribers(settings: Settings, items: list[CuratedItem]) -> None:
    """Шлёт каждому из whitelist короткое уведомление с кнопкой «Открыть» в бот."""
    if not items or not settings.bot_allowed_user_ids:
        return
    client = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    try:
        username = client.get_username()
    except Exception:  # noqa: BLE001 — без username deep-link не собрать
        log.warning("getMe не удался — уведомления не отправлены.", exc_info=True)
        return
    text, markup = build_notification(date.today(), items, username)
    for uid in settings.bot_allowed_user_ids:
        try:
            client.send(text, chat_id=uid, reply_markup=markup)
            log.info("Уведомление доставлено user_id=%s", uid)
        except Exception:  # noqa: BLE001 — напр. пользователь не нажал Start (403)
            log.warning("Уведомление не доставлено user_id=%s", uid, exc_info=True)


def _write_digest(settings: Settings, items: list[CuratedItem], digest_date: date) -> None:
    """Одна попытка записи выпуска в БД. Исключения пробрасывает наверх."""
    from .db import make_engine, make_sessionmaker, repo

    async def _run() -> None:
        engine = make_engine(settings.database_url)
        try:
            sessionmaker = make_sessionmaker(engine)
            async with sessionmaker() as session, session.begin():
                await repo.insert_digest(session, items, digest_date)
        finally:
            await engine.dispose()

    asyncio.run(_run())


def _persist_digest(settings: Settings, items: list[CuratedItem], digest_date: date) -> bool:
    """Пишет выпуск в Postgres с ретраями. True — если сохранён.

    Ретраи нужны из-за scale-to-zero у Neon: холодный компьют может не успеть
    проснуться к первой попытке (именно так был потерян выпуск 2026-08-18).
    """
    if not settings.database_url or not items:
        return False
    for attempt in range(1, PERSIST_ATTEMPTS + 1):
        try:
            _write_digest(settings, items, digest_date)
            log.info("В БД сохранён выпуск за %s: %d историй.", digest_date, len(items))
            return True
        except Exception:  # noqa: BLE001 — БД не должна ронять доставку
            last = attempt == PERSIST_ATTEMPTS
            log.warning(
                "Запись в БД не удалась (попытка %d/%d)%s",
                attempt,
                PERSIST_ATTEMPTS,
                "." if last else " — повторю.",
                exc_info=last,
            )
            if not last:
                time.sleep(PERSIST_BACKOFF[attempt - 1])
    return False


def _flush_pending(settings: Settings, spool: DigestSpool) -> None:
    """Дозаливает выпуски, зависшие в спуле с прошлых запусков."""
    if not settings.database_url:
        return
    for digest_date, items in spool.load_all():
        if _persist_digest(settings, items, digest_date):
            spool.discard(digest_date)
            log.info("Долит зависший выпуск за %s (%d историй).", digest_date, len(items))
        else:
            # БД недоступна — остальные тоже не зальются, пробуем в следующий раз.
            log.warning("Зависший выпуск за %s не залит — оставляю в спуле.", digest_date)
            return


def _alert_db_down(settings: Settings, items: list[CuratedItem], digest_date: date) -> None:
    """Сообщает, что выпуск собран, но не сохранён — открывать в боте нечего."""
    log.error("Выпуск за %s не сохранён в БД — уведомление с кнопкой не отправлено.", digest_date)
    client = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    client.send_error(  # send_error сам глотает свои исключения
        f"⚠️ Дайджест за {digest_date:%d.%m.%Y} собран ({len(items)} историй), "
        "но БД недоступна.\nСохранил локально — залью при следующем запуске."
    )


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

    try:
        proc = subprocess.run(
            [settings.claude_bin, "--version"], capture_output=True, text=True, timeout=30
        )
        ver = (proc.stdout or proc.stderr or "").strip().splitlines()
        check(f"Claude Code ({settings.claude_bin})", proc.returncode == 0, ver[0] if ver else "")
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        check(f"Claude Code ({settings.claude_bin})", False, str(exc))

    state_dir = settings.seen_path.parent
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        writable = os.access(state_dir, os.W_OK)
        check(
            f"Каталог state ({state_dir})",
            writable,
            "доступен на запись" if writable else "нет доступа на запись",
        )
    except OSError as exc:
        check(f"Каталог state ({state_dir})", False, str(exc))

    if os.environ.get("ANTHROPIC_API_KEY"):
        print(
            "⚠️  Задан ANTHROPIC_API_KEY — при подписке Max это может ломать "
            "`claude -p` (401). Убери из окружения, если курация падает."
        )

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


def main() -> None:
    setup_logging()
    if "--health" in sys.argv:
        sys.exit(0 if health_check() else 1)

    dry_run = "--dry-run" in sys.argv
    scheduled = "--scheduled" in sys.argv
    log.info("=== HN Digest старт%s ===", " (dry-run)" if dry_run else "")
    try:
        run(dry_run=dry_run, scheduled=scheduled)
    except SystemExit as exc:
        # SystemExit несёт понятное сообщение об ошибке конфигурации/окружения.
        if exc.code not in (0, None):
            log.error("%s", exc)
            _notify_failure(RuntimeError(str(exc.code)))
        raise
    except Exception as exc:  # noqa: BLE001
        log.error("Непойманная ошибка:\n%s", traceback.format_exc())
        _notify_failure(exc)
        sys.exit(1)
    log.info("=== HN Digest готово ===")
