"""
Тарифы, кэш и дельты SDK: без двойного подсчёта истории сессии.
"""

import uuid
from decimal import Decimal

import pytest

from clients.agent_types import TurnPayload
from db.models.enums import ReasoningEffort
from services.codex_token_usage import CodexTokenCounter
from services.llm_routing import TurnRoute
from services.token_measurement import measurements
from services.token_usage_types import TokenUsageSummary, with_text_cost


def route(model: str, provider: str = "anthropic") -> TurnRoute:
    return TurnRoute(
        account_id=uuid.uuid4(),
        prefix="test",
        model=model,
        effort=ReasoningEffort.MEDIUM,
        provider_effort=ReasoningEffort.MEDIUM,
        provider=provider,
    )


def usage(incoming: int, outgoing: int, cached: int = 0) -> dict[str, int]:
    return {"inputTokens": incoming, "outputTokens": outgoing, "cachedInputTokens": cached}


class TestTokenMeasurement:
    def test_anthropic_cache(self) -> None:
        result = measurements(
            TurnPayload(
                session_id="test",
                usage={
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "cache_read_input_tokens": 2000,
                    "cache_creation_input_tokens": 100,
                },
            ),
            route("claude-sonnet-4-5"),
        )[0]
        assert result.input_tokens == 3100
        assert result.output_tokens == 500
        assert result.cost_usd == Decimal("0.011475")
        assert result.pricing_version and result.rates_per_million

    def test_openai_cache(self) -> None:
        result = measurements(
            TurnPayload(
                session_id="test",
                usage={
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_input_tokens": 800,
                    "reasoning_tokens": 150,
                },
            ),
            route("gpt-5.3-codex", "openai"),
        )[0]
        assert (result.input_tokens, result.output_tokens, result.reasoning_tokens) == (
            1000,
            200,
            150,
        )
        assert result.cost_usd == Decimal("0.00329")

    @pytest.mark.parametrize("value", [None, -1, True, "1000", float("inf")])
    def test_unknown_usage(self, *, value: object) -> None:
        result = measurements(
            TurnPayload(
                session_id="test",
                usage={
                    "input_tokens": value,
                    "output_tokens": value,
                },
            ),
            route("unpriced-model"),
        )[0]
        assert result.input_tokens is None and result.output_tokens is None
        assert result.cost_usd is None

    def test_sdk_cost(self) -> None:
        result = measurements(
            TurnPayload(
                session_id="test",
                model_usage={
                    "alias-a": {
                        "canonicalModel": "claude-opus-5-5",
                        "inputTokens": 12,
                        "outputTokens": 4,
                        "costUSD": 0.02,
                    },
                    "alias-b": {
                        "canonicalModel": "custom-model",
                        "inputTokens": 6,
                        "outputTokens": 2,
                        "costUSD": 0.01,
                    },
                },
                total_cost_usd=0.03,
            ),
            route("alias-a"),
        )
        assert sum(x.cost_usd or 0 for x in result) == Decimal("0.03")
        assert {x.model for x in result} == {"claude-opus-5-5", "custom-model"}

    def test_model_aliases(self) -> None:
        result = measurements(
            TurnPayload(
                session_id="test",
                model_usage={
                    alias: {
                        "canonicalModel": "claude-opus-5-5",
                        "inputTokens": 100,
                        "outputTokens": 10,
                        "costUSD": 0.02,
                    }
                    for alias in ("alias-a", "alias-b")
                },
            ),
            route("claude-opus-5-5"),
        )
        assert len(result) == 1
        assert result[0].input_tokens == 200 and result[0].output_tokens == 20
        assert result[0].cost_usd == Decimal("0.04")

    def test_codex_turn_delta(self) -> None:
        counter = CodexTokenCounter()
        counter.start(fresh=True)
        counter.update({"total": usage(100, 10, 20), "last": usage(100, 10, 20)})
        last = counter.update({"total": usage(300, 30, 70), "last": usage(200, 20, 50)})
        assert last == counter.update({"total": usage(300, 30, 70), "last": usage(200, 20, 50)})
        assert last and last["input_tokens"] == 300
        counter.start()
        second = counter.update({"total": usage(800, 80, 170), "last": usage(500, 50, 100)})
        assert second and second["input_tokens"] == 500 and second["cache_read_input_tokens"] == 100

    def test_codex_resume(self) -> None:
        counter = CodexTokenCounter()
        counter.start()
        first = counter.update({"total": usage(11000, 1100, 9000), "last": usage(1000, 100, 800)})
        assert first and first["input_tokens"] == 1000 and first["output_tokens"] == 100
        final = counter.update({"total": usage(13000, 1300, 10600), "last": usage(2000, 200, 1600)})
        assert final and final["input_tokens"] == 3000

    def test_codex_unknown_baseline(self) -> None:
        counter = CodexTokenCounter()
        counter.start()
        assert counter.update({"total": usage(10000, 1000)}) is None

    def test_codex_counter_reset(self) -> None:
        counter = CodexTokenCounter()
        counter.start(fresh=True)
        counter.update({"total": usage(10000, 1000)})
        counter.start()
        result = counter.update({"total": usage(200, 20), "last": usage(200, 20)})
        assert result and result["input_tokens"] == 200 and result["output_tokens"] == 20


class TestEstimatedPrices:
    @pytest.mark.parametrize(
        "model,provider",
        [
            ("claude-sonnet-future", "anthropic"),
            ("gpt-future", "openai"),
            ("custom-alias", "unknown"),
        ],
    )
    def test_missing_tariff_still_has_dollar_estimate(self, model: str, provider: str) -> None:
        result = measurements(
            TurnPayload(session_id="test", usage={"input_tokens": 1000, "output_tokens": 100}),
            route(model, provider),
        )[0]
        assert result.cost_usd is not None and result.cost_usd > 0
        assert result.cost_source == "estimated_tariff"
        assert result.rates_per_million

    def test_partial_counters_do_not_invent_token_counts(self) -> None:
        result = measurements(
            TurnPayload(session_id="test", usage={"input_tokens": 1000}), route("custom-alias")
        )[0]
        assert result.cost_usd is not None and result.cost_usd > 0
        assert result.output_tokens is None

    def test_old_summary_is_priced_on_read(self) -> None:

        result = TokenUsageSummary(
            input_tokens=1000, output_tokens=100, models=["custom-alias"], cost_usd=None
        )
        assert result.cost_usd is not None and result.cost_usd > 0

    def test_text_fallback_does_not_replace_measured_cost(self) -> None:

        original = TokenUsageSummary(cost_usd=Decimal("0.42"))
        assert with_text_cost(original, "Запрос", "Ответ") is original
        estimated = with_text_cost(None, "Запрос", "Подробный ответ модели")
        assert estimated is not None and estimated.cost_usd is not None and estimated.cost_usd > 0
        assert estimated.cost_source == "text_estimate"
        assert estimated.input_tokens is None and estimated.output_tokens is None
        assert with_text_cost(None, "", "") is None

    def test_cache_is_not_charged_twice_for_unknown_model(self) -> None:
        full = measurements(
            TurnPayload(session_id="test", usage={"input_tokens": 1000, "output_tokens": 100}),
            route("gpt-future", "openai"),
        )[0]
        cached = measurements(
            TurnPayload(
                session_id="test",
                usage={"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 900},
            ),
            route("gpt-future", "openai"),
        )[0]
        assert full.cost_usd is not None and cached.cost_usd is not None
        assert 0 < cached.cost_usd < full.cost_usd


class TestModelCostFallback:
    def test_partial_model_metadata_preserves_known_sdk_cost(
        self,
    ) -> None:

        summary = TokenUsageSummary.model_validate(
            {
                "input_tokens": 1000,
                "output_tokens": 100,
                "cost_usd": None,
                "models": ["sdk-model", "unmeasured-model"],
                "by_model": [
                    {
                        "model": "sdk-model",
                        "provider": "unknown",
                        "cost_usd": "0.42",
                        "cost_source": "sdk",
                    },
                    {"model": "unmeasured-model", "provider": "unknown"},
                ],
            }
        )
        assert summary.cost_usd == Decimal("0.42")
