"""Форматирование карточки поста и подписей (HTML для Telegram)."""

from __future__ import annotations

import html
from datetime import date

from ..db.models import Post
from ..db.repo import DailySpend

SPEND_DAYS = 7  # сколько последних выпусков показать в /stats
_CONSOLE_COST_URL = "https://platform.claude.com/spending/cost"

_MONTHS_RU = (
    "янв",
    "фев",
    "мар",
    "апр",
    "май",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)


def fmt_date(d: date) -> str:
    """`2026-07-12` → `12 июл 2026`."""
    return f"{d.day} {_MONTHS_RU[d.month - 1]} {d.year}"


def fmt_date_short(d: date) -> str:
    """`2026-07-12` → `12 июл`."""
    return f"{d.day} {_MONTHS_RU[d.month - 1]}"


def _lead_emoji(s: str) -> str:
    """Ведущий эмодзи из строки вида '🤖 AI' → '🤖' (пусто, если нет)."""
    s = s.strip()
    return s.split(" ", 1)[0] if s else ""


def _esc(s: str) -> str:
    """Схлопывает пробелы и экранирует HTML."""
    return html.escape(" ".join(s.split()))


def render_card(post: Post, idx: int, total: int, is_new: bool) -> str:
    """HTML-текст карточки поста для одного сообщения."""
    head_bits = [
        f"📅 {fmt_date_short(post.digest_date)}",
        f"{idx + 1}/{total}",
    ]
    tag_emoji = _lead_emoji(post.tag)
    if tag_emoji:
        head_bits.append(tag_emoji)
    if is_new:
        head_bits.append("🆕")
    parts = [" · ".join(head_bits), f"<b>{_esc(post.title_ru)}</b>"]
    if post.summary:
        parts.append(f"<blockquote>{_esc(post.summary)}</blockquote>")
    if post.why:
        parts.append(f"💡 {_esc(post.why)}")
    if post.verdict:
        parts.append(f"Вердикт: {_esc(post.verdict)}")
    parts.append(f"👍 {post.points} · 💬 {post.num_comments}")
    return "\n".join(parts)


def _tokens(n: int) -> str:
    return f"{n / 1000:.1f}k"


def render_spend(days: list[DailySpend], today: date) -> str:
    """Сводка расходов для /stats. `days` — свежие сверху."""
    lines = ["💳 <b>Расходы на Claude API</b>"]
    if days:
        total = sum(d.cost_usd for d in days)
        month = sum(
            d.cost_usd
            for d in days
            if (d.digest_date.year, d.digest_date.month) == (today.year, today.month)
        )
        avg = total / len(days)
        lines += [
            f"За {_MONTHS_RU[today.month - 1]} {today.year}: <b>${month:.2f}</b>",
            f"Всего с {fmt_date(days[-1].digest_date)}: ${total:.2f}",
            f"В среднем за выпуск: ${avg:.2f}, это около ${avg * 30:.2f} за 30 дней",
            "",
            "<b>Последние выпуски</b> (токены: вход → выход)",
        ]
        for d in days[:SPEND_DAYS]:
            tokens = f"{_tokens(d.input_tokens)} → {_tokens(d.output_tokens)}"
            lines.append(f"{fmt_date_short(d.digest_date)} · ${d.cost_usd:.3f} · {tokens}")
        unpriced = sum(d.unpriced for d in days)
        if unpriced:
            lines += ["", f"⚠️ Запросов без известной цены: {unpriced}, в суммы они не вошли."]
    else:
        lines.append("Данных пока нет: учёт начнётся со следующего выпуска.")
    lines += ["", f'Это расчёт по токенам. Точный счёт: <a href="{_CONSOLE_COST_URL}">Console</a>']
    return "\n".join(lines)


def saved_button_label(post: Post) -> str:
    """Короткая подпись поста в списке сохранённых."""
    title = post.title_ru.strip() or post.hn_id
    if len(title) > 40:
        title = title[:39].rstrip() + "…"
    return f"⭐ {title} · {fmt_date_short(post.digest_date)}"


def date_button_label(d: date, total: int, unviewed: int) -> str:
    """Подпись дня в списке дат: с бейджем непросмотренного либо галочкой."""
    badge = f"🆕 {unviewed}" if unviewed else "✓"
    return f"{fmt_date(d)} · {total} · {badge}"
