"""Бюджет проверки обязателен для app, БД и сборки образов."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from db.models.test_runs import TestRun
from services import test_runs
from services.errors import ValidationError
from services.test_resources import MIB, limit_test_services, memory_bytes
from services.test_resources import TestResourceBudget as Budget


class TestResourceBudget:
    @pytest.mark.parametrize("count", [1, 2, 4])
    def test_aggregate_budget(self, count: int) -> None:
        services: dict[str, Any] = {str(n): {} for n in range(count)}
        budget = Budget(memory=1024 * MIB, cpus=1, pids=128)
        limit_test_services(services, budget)
        assert sum(s["mem_limit"] for s in services.values()) <= budget.memory
        assert sum(s["cpus"] for s in services.values()) <= budget.cpus
        for service in services.values():
            assert service["scale"] == 1
            assert service["memswap_limit"] == service["mem_limit"]
            assert service["pids_limit"] == 128
            assert int(service["deploy"]["resources"]["limits"]["memory"]) == service["mem_limit"]

    def test_smaller_limits_and_reservations(
        self,
    ) -> None:
        services: dict[str, Any] = {
            "app": {
                "mem_limit": "128m",
                "cpus": 0.1,
                "pids_limit": 32,
                "scale": 20,
                "cpu_quota": 100000,
                "cpu_period": 100000,
                "mem_reservation": "2g",
                "memswap_limit": -1,
                "deploy": {
                    "resources": {
                        "limits": {"memory": "64m", "cpus": "0.05", "pids": 16},
                        "reservations": {"memory": "1g", "cpus": "2"},
                    }
                },
            }
        }
        limit_test_services(services, Budget(memory=1024 * MIB, cpus=1, pids=128))
        service = services["app"]
        assert (
            service["mem_limit"]
            == service["memswap_limit"]
            == service["mem_reservation"]
            == 64 * MIB
        )
        assert service["cpus"] == 0.05
        assert service["pids_limit"] == 16
        assert "cpu_quota" not in service and "cpu_period" not in service
        assert service["deploy"]["resources"]["reservations"] == {
            "memory": str(64 * MIB),
            "cpus": "0.05",
        }

    @pytest.mark.parametrize(
        ("raw", "expected"), [(123, 123), ("128m", 128 * MIB), ("1GiB", 1024 * MIB)]
    )
    def test_memory_units(self, raw: str | int, expected: int) -> None:
        assert memory_bytes(raw) == expected

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("TRACKER_TEST_MEMORY_MB", "0"),
            ("TRACKER_TEST_CPUS", "nan"),
            ("TRACKER_TEST_CPUS", "0"),
            ("TRACKER_TEST_PIDS_LIMIT", "-1"),
        ],
    )
    def test_invalid_budget(self, key: str, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(key, value)
        with pytest.raises(ValidationError):
            Budget.from_environment()

    def test_too_many_services(
        self,
    ) -> None:
        with pytest.raises(ValidationError, match="Слишком много"):
            limit_test_services({str(n): {} for n in range(17)}, Budget(1024 * MIB, 1, 128))

    @pytest.mark.parametrize(
        "failure", [None, RuntimeError("Сбой сборки"), asyncio.CancelledError()]
    )
    async def test_builder_limits_and_cleanup(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: BaseException | None,
    ) -> None:
        commands: list[list[str]] = []

        async def command(args: list[str], **_kwargs: object) -> str:
            commands.append(args)
            if failure is not None and "build" in args:
                raise failure
            return ""

        executor = test_runs.ComposeExecutor(TestRun(id=uuid.uuid4(), logs=""), tmp_path)
        monkeypatch.setattr(executor, "command", command)
        cleanup = AsyncMock()
        monkeypatch.setattr(test_runs, "docker_command", cleanup)
        if failure:
            with pytest.raises(type(failure)):
                await test_runs.build_test_images(executor)
        else:
            await test_runs.build_test_images(executor)
        create, build = commands
        assert "memory=1073741824" in create
        assert "memory-swap=1073741824" in create
        assert "cpu-quota=100000" in create
        assert "default-load=true" in create
        assert "--builder" in build
        cleanup.assert_awaited_once_with(
            "buildx", "rm", "--force", test_runs.project_name(executor.run.id)
        )
        assert "max-parallelism = 1" in (tmp_path / "buildkit.toml").read_text()

    def test_smaller_legacy_cpu_quota_is_kept(
        self,
    ) -> None:
        services: dict[str, Any] = {"app": {"cpu_quota": 25000, "cpu_period": 100000}}
        limit_test_services(services, Budget(1024 * MIB, 1, 128))
        assert services["app"]["cpus"] == 0.25

    @pytest.mark.parametrize("build_failed", [False, True])
    async def test_cleanup_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        build_failed: bool,
    ) -> None:
        executor = test_runs.ComposeExecutor(TestRun(id=uuid.uuid4(), logs=""), tmp_path)
        command = AsyncMock(
            side_effect=["", RuntimeError("Сбой сборки")] if build_failed else ["", ""]
        )
        monkeypatch.setattr(executor, "command", command)
        monkeypatch.setattr(
            test_runs, "docker_command", AsyncMock(side_effect=RuntimeError("Сбой очистки"))
        )
        with pytest.raises(RuntimeError, match="Сбой сборки" if build_failed else "Сбой очистки"):
            await test_runs.build_test_images(executor)
