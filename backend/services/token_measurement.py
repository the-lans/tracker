"""
Нормализация SDK без оценивания токенов по длине текста.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from clients.agent_types import TurnPayload
from services.llm_routing import TurnRoute
from services.token_usage_types import TokenMeasurement

PRICE_CATALOG = json.loads(Path(__file__).with_name("token_prices.json").read_text())
MILLION = Decimal(1_000_000)
ONE_HOUR_CACHE_MULTIPLIER = Decimal(2)


def counter(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def money(value: object) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    return result if result.is_finite() and result >= 0 else None


def measurements(payload: TurnPayload, route: TurnRoute | None) -> list[TokenMeasurement]:
    provider = route.provider if route else "unknown"
    if payload.model_usage:
        grouped: dict[str, TokenMeasurement] = {}
        for model, data in payload.model_usage.items():
            if not isinstance(data, dict):
                continue
            part = measurement(
                str(data.get("canonicalModel") or model),
                provider,
                data,
                reported_cost=data.get("costUSD"),
                anthropic=True,
            )
            previous = grouped.get(part.model)
            if previous is not None:
                for field in ("input_tokens", "output_tokens", "cost_usd"):
                    left, right = getattr(previous, field), getattr(part, field)
                    setattr(
                        part,
                        field,
                        left + right if left is not None and right is not None else None,
                    )
                part.cache_read_tokens += previous.cache_read_tokens
                part.cache_write_tokens += previous.cache_write_tokens
                part.reasoning_tokens += previous.reasoning_tokens
                if part.cost_source != previous.cost_source:
                    part.cost_source = "mixed"
            grouped[part.model] = part
        if grouped:
            return list(grouped.values())
    return [
        measurement(
            route.model if route else "unknown",
            provider,
            payload.usage or {},
            reported_cost=payload.total_cost_usd,
            anthropic=provider != "openai",
        )
    ]


def measurement(
    model: str, provider: str, raw: dict[str, Any], *, reported_cost: object, anthropic: bool
) -> TokenMeasurement:
    incoming = counter(raw.get("input_tokens", raw.get("inputTokens")))
    outgoing = counter(raw.get("output_tokens", raw.get("outputTokens")))
    cached = counter(raw.get("cache_read_input_tokens", raw.get("cacheReadInputTokens"))) or 0
    written = (
        counter(raw.get("cache_creation_input_tokens", raw.get("cacheCreationInputTokens"))) or 0
    )
    reasoning = counter(raw.get("reasoning_tokens", raw.get("reasoningOutputTokens"))) or 0
    if anthropic and incoming is not None:
        incoming += cached + written
    if incoming is not None and cached + written > incoming:
        incoming = None
    result = TokenMeasurement(
        model=model,
        provider=provider,
        input_tokens=incoming,
        output_tokens=outgoing,
        cache_read_tokens=cached,
        cache_write_tokens=written,
        reasoning_tokens=reasoning,
    )
    canonical = re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$", "", model.rsplit("/", 1)[-1])
    rates = PRICE_CATALOG["models"].get(canonical)
    reported = money(reported_cost)
    if reported is not None and (reported > 0 or incoming == outgoing == 0):
        result.cost_usd, result.cost_source = reported, "sdk"
    elif rates is not None and incoming is not None and outgoing is not None:
        input_price, output_price, cache_price, write_price = [
            Decimal(str(value)) for value in rates
        ]
        cache_detail = raw.get("cache_creation")
        if not isinstance(cache_detail, dict):
            cache_detail = {}
        one_hour = min(counter(cache_detail.get("ephemeral_1h_input_tokens")) or 0, written)
        result.cost_usd = (
            (incoming - cached - written) * input_price
            + outgoing * output_price
            + cached * cache_price
            + (written - one_hour) * write_price
            + one_hour * input_price * ONE_HOUR_CACHE_MULTIPLIER
        ) / MILLION
        result.cost_source = "standard_tariff"
    if rates is not None:
        result.pricing_version = PRICE_CATALOG["version"]
        result.rates_per_million = [str(value) for value in rates]
    return result
