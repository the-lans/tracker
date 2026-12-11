"""Историческая оценка не смешивает разные проверки и не скрывает свежие пики."""

from pathlib import Path
from typing import Any

import pytest

from services import test_memory_history as history
from services.test_resources import MIB


@pytest.fixture
def observations() -> list[dict[str, Any]]:
    def row(value: int, **sample: Any) -> dict[str, Any]:
        return {
            "memory_history": {"keys": {"build": "b", "run": "r"}},
            "memory_observations": {
                "run": {
                    "complete": True,
                    "samples": 3,
                    "combined_peak_bytes": value * MIB,
                    **sample,
                }
            },
        }

    return [row(400), row(100), row(800, complete=False), row(900, complete=False, oom=True)]


class TestHistoryEstimate:
    def test_empty_history_and_explicit_floor(self) -> None:
        assert history.estimate([], 256 * MIB) == {
            "memory": 256 * MIB,
            "source": "default",
            "samples": 0,
            "partial_samples": 0,
        }
        assert history.estimate([100 * MIB], 768 * MIB)["memory"] == 768 * MIB

    def test_recent_peak_is_not_averaged_away(self) -> None:
        value = history.estimate([100 * MIB] * 10 + [800 * MIB], 256 * MIB)
        assert value["memory"] == 920 * MIB
        assert value["samples"] == 11 and value["source"] == "history"

    def test_fresh_values_get_more_weight(self) -> None:
        low = history.estimate([1000 * MIB] + [100 * MIB] * 10, 0)
        high = history.estimate([100 * MIB] * 10 + [1000 * MIB], 0)
        assert high["memory"] > low["memory"]

    def test_incomplete_samples_cannot_lower_estimate(
        self, observations: list[dict[str, Any]]
    ) -> None:
        learned = history.history_estimate(observations, {"run": "r"}, "run", 0)
        assert learned["memory"] == 1035 * MIB
        assert learned["samples"] == 4 and learned["partial_samples"] == 2
        assert (
            history.history_estimate(observations, {"run": "other"}, "run", 256 * MIB)["samples"]
            == 0
        )
        assert (
            history.history_estimate(observations, {"build": "b"}, "build", 512 * MIB)["samples"]
            == 0
        )

    def test_history_is_bounded(self) -> None:
        assert history.estimate([100 * MIB] * 50, 0)["samples"] == 20


class TestConfigurationKeys:
    def test_code_changes_reuse_history_dependencies_invalidate(self, tmp_path: Path) -> None:
        profile = {"commands": {"unit": "pytest tests/unit", "integration": "pytest tests/api"}}
        (tmp_path / "Dockerfile").write_text("FROM python:3.14")
        (tmp_path / "uv.lock").write_text("version=1")
        first = history.configuration_keys(profile, tmp_path, "unit")
        (tmp_path / "app.py").write_text("changed = True")
        assert history.configuration_keys(profile, tmp_path, "unit") == first
        integration = history.configuration_keys(profile, tmp_path, "integration")
        assert integration["build"] == first["build"] and integration["run"] != first["run"]
        (tmp_path / "uv.lock").write_text("version=2")
        changed = history.configuration_keys(profile, tmp_path, "unit")
        assert changed["build"] != first["build"] and changed["run"] != first["run"]

    def test_no_secrets_in_metadata(self, tmp_path: Path) -> None:
        keys = history.configuration_keys({"environment": {"PASSWORD": "secret"}}, tmp_path, "unit")
        assert "secret" not in str(keys)
        other = history.configuration_keys(
            {"environment": {"PASSWORD": "changed"}}, tmp_path, "unit"
        )
        assert keys["run"] != other["run"]


def test_build_cache_states_are_not_mixed() -> None:
    rows = [
        {
            "memory_history": {"keys": {"build": "b"}, "cache": cache},
            "memory_observations": {
                "build": {"complete": True, "samples": 3, "combined_peak_bytes": peak * MIB}
            },
        }
        for cache, peak in [("available", 500), ("cold", 1000), ("unavailable", 1100)]
    ]
    assert (
        history.history_estimate(rows, {"build": "b"}, "build", 0, "available")["memory"]
        == 575 * MIB
    )
    assert (
        history.history_estimate(rows, {"build": "b"}, "build", 0, "cold")["memory"] == 1150 * MIB
    )


def test_nested_build_dependencies_invalidate_estimate(tmp_path: Path) -> None:
    (tmp_path / "compose.yml").write_text(
        "services:\n  app:\n    build:\n      context: ./backend\n"
    )
    folder = tmp_path / "backend"
    folder.mkdir()
    (folder / "Dockerfile").write_text("FROM python:3.14")
    lock = folder / "uv.lock"
    lock.write_text("v1")
    first = history.configuration_keys({}, tmp_path, "unit")
    lock.write_text("v2")
    assert history.configuration_keys({}, tmp_path, "unit")["build"] != first["build"]
    assert history.configuration_keys({}, tmp_path / "missing", "unit") == {}
    assert history.history_estimate([], {}, "run", 0)["samples"] == 0


def test_pool_dsn_changes_do_not_break_history(tmp_path: Path) -> None:
    original = {"environment": {"DATABASE_URL": "repository-dsn"}}
    first = history.configuration_keys(original, tmp_path, "unit")
    routed = {
        "environment": {"DATABASE_URL": "temporary-run-specific-dsn"},
        "memory_history": {"environment_key": history.environment_key(original)},
    }
    assert history.configuration_keys(routed, tmp_path, "unit") == first


def test_partial_history_keeps_previous_estimate_without_compounding_margin() -> None:
    rows = [
        {
            "memory_history": {"keys": {"run": "r"}, "estimates": {"run": {"memory": 900 * MIB}}},
            "memory_observations": {
                "run": {"complete": False, "samples": 2, "combined_peak_bytes": 100 * MIB}
            },
        }
    ] * 25
    learned = history.history_estimate(rows, {"run": "r"}, "run", 256 * MIB)
    assert learned["memory"] == 900 * MIB
    assert learned["samples"] == learned["partial_samples"] == 20
