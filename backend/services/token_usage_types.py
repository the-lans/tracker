"""
Общий контракт измерений токенов, кэша и условной стоимости.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field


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
    by_model: list[TokenMeasurement] = Field(default_factory=list)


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
