"""
Общий контракт измерений токенов, кэша и условной стоимости.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field, model_validator

from services.token_pricing import PRICE_CATALOG, model_rates, token_price


class TokenMeasurement(BaseModel):
    model: str
    provider: str
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    cost_usd: Decimal | None = Field(default=None, ge=0)
    cost_source: str | None = None
    pricing_version: str | None = None
    rates_per_million: list[str] | None = None

    @model_validator(mode="after")
    def estimate_missing_cost(self) -> TokenMeasurement:
        if self.cost_usd is None:
            rates, fallback = model_rates(self.model, self.provider)
            self.cost_usd = token_price(
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
                rates,
            )
            if self.cost_usd is not None:
                self.cost_source = "estimated_tariff" if fallback else "standard_tariff"
                self.pricing_version = PRICE_CATALOG["version"]
                self.rates_per_million = [str(x) for x in rates]
        return self


class TokenUsageSummary(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: Decimal | None = None
    turns: int = 0
    measured_turns: int = 0
    priced_turns: int = 0
    models: list[str] = Field(default_factory=list)
    pricing_versions: list[str] = Field(default_factory=list)
    cost_source: str | None = None
    by_model: list[TokenMeasurement] = Field(default_factory=list)

    @model_validator(mode="after")
    def estimate_missing_cost(self) -> TokenUsageSummary:
        if self.cost_usd is None:
            known_costs = [x.cost_usd for x in self.by_model if x.cost_usd is not None]
            if known_costs:
                self.cost_usd = sum(known_costs, Decimal(0))
            else:
                rates, _ = model_rates(self.models[0] if len(self.models) == 1 else "unknown")
                self.cost_usd = token_price(
                    self.input_tokens,
                    self.output_tokens,
                    self.cache_read_tokens,
                    self.cache_write_tokens,
                    rates,
                )
        return self


class NodeUsageStatistics(BaseModel):
    runs: int = 0
    successful_runs: int = 0
    failed_runs: int = 0
    measured_runs: int = 0
    priced_runs: int = 0
    totals: TokenUsageSummary = Field(default_factory=TokenUsageSummary)
    average_input_tokens: float | None = None
    average_output_tokens: float | None = None
    average_cost_usd: Decimal | None = None


def with_text_cost(
    usage: TokenUsageSummary | None,
    prompt: str | None,
    output: str | None,
    model: str | None = None,
) -> TokenUsageSummary | None:
    """Для старых ответов без счётчиков — оценка по доступному тексту, не полный контекст."""
    if (usage is not None and usage.cost_usd is not None) or not output:
        return usage
    # Четыре байта UTF-8 на токен — грубая оценка, счётчики SDK ею не подменяем.
    incoming = (len((prompt or "").encode("utf-8")) + 3) // 4
    outgoing = (len(output.encode("utf-8")) + 3) // 4
    rates, _ = model_rates(model or "unknown")
    cost = token_price(incoming, outgoing, 0, 0, rates)
    base = usage or TokenUsageSummary(turns=1, models=[model] if model else [])
    return base.model_copy(
        update={
            "cost_usd": cost,
            "cost_source": "text_estimate",
            "priced_turns": base.turns,
            "pricing_versions": sorted(set([*base.pricing_versions, PRICE_CATALOG["version"]])),
        }
    )
