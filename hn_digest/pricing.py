"""Стоимость запросов к Claude API по токенам из ответа.

Это расчёт, а не счёт: точную сумму показывает Claude Console.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

# $ за миллион токенов (вход, выход), https://platform.claude.com/docs/en/about-claude/pricing
# Сверено 2026-12-26. Модели вне таблицы учитываются в токенах, но без суммы.
PRICES: dict[str, tuple[Decimal, Decimal]] = {
    "claude-opus-5-6": (Decimal(4), Decimal(20)),
    "claude-opus-5-5": (Decimal(4), Decimal(20)),
    "claude-opus-5": (Decimal(5), Decimal(25)),
    "claude-opus-4-8": (Decimal(5), Decimal(25)),
    "claude-sonnet-5-6": (Decimal(2), Decimal(10)),
    "claude-sonnet-5-5": (Decimal(2), Decimal(10)),
    "claude-sonnet-5": (Decimal(2), Decimal(10)),
}
_MTOK = Decimal(1_000_000)


@dataclass(slots=True, frozen=True)
class Usage:
    """Токены одной попытки модели. cost_usd=None — цена модели неизвестна."""

    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None


def cost(model: str, input_tokens: int, output_tokens: int) -> Decimal | None:
    price = PRICES.get(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / _MTOK


def usage_from_message(message: Any) -> list[Usage]:
    """Расход по попыткам: при fallback запрос обслуживают две модели с разной ценой.

    Верхний `usage` описывает только последнюю попытку, поэтому берём `iterations`.
    Отказ до начала ответа API может и не тарифицировать, тогда сумма чуть завышена.
    Кэш промпта бот не использует, его токены здесь не учитываются.
    """
    attempts = message.usage.iterations or [message.usage]
    result: list[Usage] = []
    for a in attempts:
        model = getattr(a, "model", None) or message.model
        tokens = (a.input_tokens, a.output_tokens)
        result.append(Usage(model, *tokens, cost(model, *tokens)))
    return result
