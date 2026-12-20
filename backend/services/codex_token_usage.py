"""
Дельта накопительных счётчиков Codex вместо расхода всей сессии.
"""

from __future__ import annotations

from typing import Any

_FIELDS = ("inputTokens", "outputTokens", "cachedInputTokens", "reasoningOutputTokens")


def counters(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, dict) or not {"inputTokens", "outputTokens"}.issubset(raw):
        return None
    result = {key: raw.get(key, 0) for key in _FIELDS}
    if any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in result.values()
    ):
        return None
    return result


class CodexTokenCounter:
    def __init__(self) -> None:
        self.previous: dict[str, int] | None = None
        self.baseline: dict[str, int] | None = None

    def start(self, *, fresh: bool = False) -> None:
        self.baseline = (
            self.previous.copy()
            if self.previous is not None
            else ({key: 0 for key in _FIELDS} if fresh else None)
        )

    def update(self, raw: Any) -> dict[str, int] | None:
        if not isinstance(raw, dict) or (total := counters(raw.get("total"))) is None:
            return None
        if self.baseline is None or any(total[key] < self.baseline[key] for key in _FIELDS):
            last = counters(raw.get("last"))
            if last is None or any(last[key] > total[key] for key in _FIELDS):
                self.previous = total
                return None
            self.baseline = {key: total[key] - last[key] for key in _FIELDS}
        self.previous = total
        delta = {key: total[key] - self.baseline[key] for key in _FIELDS}
        return {
            "input_tokens": delta["inputTokens"],
            "output_tokens": delta["outputTokens"],
            "cache_read_input_tokens": delta["cachedInputTokens"],
            "reasoning_tokens": delta["reasoningOutputTokens"],
        }
