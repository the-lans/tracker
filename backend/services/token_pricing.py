"""Условный API-эквивалент: точный тариф или явно выбранный тариф-аналог."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

PRICE_CATALOG = json.loads(Path(__file__).with_name("token_prices.json").read_text())
MILLION = Decimal(1_000_000)


def model_rates(model: str, provider: str = "unknown") -> tuple[list[Decimal], bool]:
    canonical = re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$", "", model.rsplit("/", 1)[-1]).lower()
    known = PRICE_CATALOG["models"]
    if canonical in known:
        return [Decimal(str(x)) for x in known[canonical]], False
    for name in sorted(known, key=len, reverse=True):
        if canonical.startswith(name + "-") or canonical.startswith(name + ":"):
            return [Decimal(str(x)) for x in known[name]], True
    families = PRICE_CATALOG["fallback_models"]
    for family, reference in families.items():
        if canonical.startswith(family):
            return [Decimal(str(x)) for x in known[reference]], True
    reference = "claude-sonnet-5-6" if provider == "anthropic" else "gpt-6.2-sol"
    return [Decimal(str(x)) for x in known[reference]], True


def token_price(
    incoming: int | None, outgoing: int | None, cached: int, written: int, rates: list[Decimal]
) -> Decimal | None:
    if incoming is None and outgoing is None and not cached and not written:
        return None
    # При неполных счётчиках оценивается доступная часть, без выдуманных токенов.
    regular = max(0, (incoming or 0) - cached - written)
    return (
        regular * rates[0] + (outgoing or 0) * rates[1] + cached * rates[2] + written * rates[3]
    ) / MILLION
