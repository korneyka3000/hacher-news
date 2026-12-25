"""Тонкий клиент Telegram Bot API."""

from __future__ import annotations

import json
import time

import httpx

from .logging_setup import get_logger

log = get_logger(__name__)

USER_AGENT = "hn-digest/0.2"


class TelegramError(RuntimeError):
    """Отказ Bot API. Наследует RuntimeError: вызывающим обычно хватает текста."""

    def __init__(self, body: dict) -> None:
        super().__init__(f"Telegram отклонил сообщение: {body}")
        self.code = int(body.get("error_code", 0))
        self.description = str(body.get("description", ""))
        self.retry_after = int((body.get("parameters") or {}).get("retry_after", 0))

    @property
    def unreachable(self) -> bool:
        """Писать этому человеку нельзя: бот заблокирован, аккаунт удалён или нет чата."""
        return self.code == 403 or "chat not found" in self.description

    @property
    def permanent(self) -> bool:
        """Повтор того же запроса даст тот же отказ."""
        return 400 <= self.code < 500 and self.code != 429


class TelegramClient:
    def __init__(self, token: str, chat_id: str) -> None:
        self._base = f"https://api.telegram.org/bot{token}"
        self._chat_id = chat_id

    def send(
        self,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        chat_id: str | int | None = None,
        reply_markup: dict | None = None,
    ) -> None:
        payload = {
            "chat_id": chat_id if chat_id is not None else self._chat_id,
            "text": text,
            "disable_web_page_preview": "true",
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        resp = httpx.post(
            f"{self._base}/sendMessage",
            data=payload,
            headers={"User-Agent": USER_AGENT},
            timeout=30.0,
        )
        body = resp.json()
        if not body.get("ok"):
            raise TelegramError(body)

    def get_username(self) -> str:
        """Возвращает @username бота (для сборки deep-link) через getMe."""
        resp = httpx.get(f"{self._base}/getMe", headers={"User-Agent": USER_AGENT}, timeout=30.0)
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"getMe не удался: {body}")
        return body["result"]["username"]

    def send_all(self, messages: list[str]) -> None:
        for idx, msg in enumerate(messages, 1):
            self.send(msg)
            log.info("Отправлено сообщение %s/%s", idx, len(messages))
            time.sleep(1)  # щадим лимиты Telegram

    def send_error(self, text: str) -> None:
        """Уведомление об ошибке. Без parse_mode и глотает свои исключения,
        чтобы обработчик падения сам не упал."""
        try:
            self.send(text, parse_mode=None)
        except Exception as exc:  # noqa: BLE001
            log.error("Не удалось отправить уведомление об ошибке: %s", exc)
