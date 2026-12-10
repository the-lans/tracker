"""Бюджет проверки обязателен для app, БД и сборки образов."""

from __future__ import annotations

import asyncio
import json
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
from services.test_run_metrics import RunResources, TestRunMonitor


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
        assert "memory=2147483648" in create
        assert "memory-swap=2147483648" in create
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


class TestRoleBudgets:
    def test_selected_app_gets_remaining_memory(self) -> None:
        services: dict[str, Any] = {
            "app": {},
            "master_db": {"image": "mysql:8.0"},
            "db": {"image": "postgres:16-alpine"},
            "cache": {"image": "redis:7"},
        }
        limit_test_services(services, Budget(2048 * MIB, 1, 128), main_service="app")
        assert {k: v["mem_limit"] // MIB for k, v in services.items()} == {
            "app": 1216,
            "master_db": 512,
            "db": 256,
            "cache": 64,
        }
        assert sum(v["cpus"] for v in services.values()) == 1
        assert services["master_db"]["cpus"] == 0.25

    def test_lint_gets_entire_budget(self) -> None:
        services: dict[str, Any] = {"app": {}}
        limit_test_services(services, Budget(2048 * MIB, 1, 128), main_service="app")
        assert services["app"]["mem_limit"] == 2048 * MIB
        assert services["app"]["cpus"] == 1

    def test_smaller_dependency_cap(self) -> None:
        services: dict[str, Any] = {"app": {}, "db": {"image": "postgres:16", "mem_limit": "128m"}}
        limit_test_services(services, Budget(2048 * MIB, 1, 128), main_service="app")
        assert services["db"]["mem_limit"] == 128 * MIB
        assert services["app"]["mem_limit"] == 1920 * MIB

    def test_small_budget_rejected_before_launch(self) -> None:
        with pytest.raises(ValidationError, match="недостаточно"):
            limit_test_services(
                {"app": {}, "db": {"image": "mysql:8"}},
                Budget(512 * MIB, 1, 128),
                main_service="app",
            )

    def test_lint_without_dependencies(self) -> None:
        config: dict[str, Any] = {"services": {"app": {"depends_on": {"db": {}}}}}
        selected = test_runs.select_test_services(config, "app", start_dependencies=False)
        assert list(selected["services"]) == ["app"]
        assert selected["services"]["app"]["depends_on"] == {}
        assert config["services"]["app"]["depends_on"] == {"db": {}}
        with pytest.raises(ValidationError):
            test_runs.select_test_services(config, "app")

    def test_tests_keep_transitive_dependencies(self) -> None:
        config: dict[str, Any] = {
            "services": {
                "app": {"depends_on": {"db": {}}},
                "db": {"depends_on": {"cache": {}}},
                "cache": {},
                "unused": {},
            }
        }
        selected = test_runs.select_test_services(config, "app")
        assert set(selected["services"]) == {"app", "db", "cache"}


class TestLintPreparation:
    @pytest.mark.parametrize("dependencies", [False, True])
    async def test_selected_services(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        dependencies: bool,
    ) -> None:
        repository = tmp_path / "repository"
        (repository / ".git").mkdir(parents=True)
        directory = tmp_path / "runs" / "run"
        directory.mkdir(parents=True)
        run = TestRun(
            id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            logs="",
            check="lint",
            repository_name="repository",
            profile={
                "compose_files": ["compose.yml"],
                "service": "app",
                "commands": {"lint": "ruff check app"},
                "start_dependencies": {"lint": True} if dependencies else {},
            },
        )
        executor = test_runs.ComposeExecutor(run, directory)
        config: dict[str, Any] = {
            "services": {
                "app": {"depends_on": {"master_db": {}, "db": {}, "redis": {}}},
                "master_db": {"image": "mysql:8"},
                "db": {"image": "postgres:16"},
                "redis": {"image": "redis:7"},
            }
        }
        commands: list[list[str]] = []

        def snapshot(source: Path, destination: Path) -> None:
            destination.mkdir()
            (destination / "compose.yml").write_text("services: {}")

        async def command(args: list[str], **kwargs: Any) -> str:

            commands.append(args)
            return json.dumps(config)

        monkeypatch.setattr(test_runs, "snapshot_repository", snapshot)
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        monkeypatch.setattr(test_runs, "prepare_local_base_images", AsyncMock())
        monkeypatch.setattr(executor, "command", command)
        monkeypatch.setenv("TRACKER_TEST_MEMORY_MB", "2048")
        await test_runs.prepare(executor)

        result = json.loads((directory / "compose.json").read_text())
        assert (len(result["services"]) == 4) is dependencies
        assert any("up" in args for args in commands) is dependencies
        assert result["services"]["app"]["mem_limit"] == (1216 if dependencies else 2048) * MIB


class TestBuiltDatabaseBudget:
    async def test_built_mysql_budget(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        monkeypatch.setenv("TRACKER_TEST_MEMORY_MB", "2048")
        run_id = uuid.uuid4()
        result = await test_runs.isolated_config(
            {
                "services": {
                    "app": {},
                    "master_db": {
                        "image": "mysql:8.0",
                        "build": {"context": str(tmp_path)},
                    },
                }
            },
            snapshot=tmp_path,
            run_id=run_id,
            main_service="app",
        )
        mysql = result["services"]["master_db"]
        assert mysql["image"] == f"{test_runs.project_name(run_id)}-master_db:latest"
        assert mysql["mem_limit"] == 512 * MIB
        assert mysql["cpus"] == pytest.approx(4 / 13)


class TestUnusedComposeResources:
    @pytest.mark.parametrize("enabled", [False, True])
    async def test_external_resources(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        enabled: bool,
    ) -> None:
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        config: dict[str, Any] = {
            "services": {
                "app": {"depends_on": {"db": {}}},
                "db": {
                    "image": "mysql:8",
                    "networks": {"database": {}},
                    "volumes": [{"type": "volume", "source": "data", "target": "/var/lib/mysql"}],
                    "configs": [{"source": "db_config"}],
                    "secrets": ["db_password"],
                },
            },
            "volumes": {"data": {"external": True}},
            "networks": {"default": {}, "database": {"external": True}},
            "configs": {"db_config": {"file": "db.conf"}},
            "secrets": {"db_password": {"file": "secret.txt"}},
        }
        selected = test_runs.select_test_services(config, "app", start_dependencies=enabled)
        if enabled:
            with pytest.raises(ValidationError, match="внешние тома"):
                await test_runs.isolated_config(
                    selected, snapshot=tmp_path, run_id=uuid.uuid4(), main_service="app"
                )
        else:
            assert not selected["volumes"] and not selected["configs"] and not selected["secrets"]
            assert list(selected["networks"]) == ["default"]
            result = await test_runs.isolated_config(
                selected, snapshot=tmp_path, run_id=uuid.uuid4(), main_service="app"
            )
            assert list(result["services"]) == ["app"]
        assert config["volumes"]["data"]["external"] is True


class TestBuilderDiagnosticOrder:
    @pytest.mark.parametrize("failure", [None, "build", "capture"])
    async def test_capture_before_cleanup(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: str | None,
    ) -> None:

        run_id = uuid.uuid4()
        executor = test_runs.ComposeExecutor(TestRun(id=run_id, logs=""), tmp_path)
        monitor = TestRunMonitor(run_id, AsyncMock(), lambda t: t)
        executor.resource_monitor = monitor
        events: list[str] = []

        async def command(args: list[str], **kwargs: Any) -> str:
            if "build" in args and failure == "build":
                raise RuntimeError("build failed")
            return ""

        async def capture(*, failed: bool) -> RunResources:
            events.append("capture")
            assert failed == (failure == "build")
            if failure == "capture":
                raise RuntimeError("metrics failed")
            return RunResources()

        async def update(*args: Any, **kwargs: Any) -> None:
            events.append("persist")

        async def remove(*args: str) -> str:
            events.append("remove")
            return ""

        monkeypatch.setattr(executor, "command", command)
        monkeypatch.setattr(monitor, "capture", capture)
        monkeypatch.setattr(test_runs, "update_run", update)
        monkeypatch.setattr(test_runs, "docker_command", remove)
        if failure == "build":
            with pytest.raises(RuntimeError, match="build failed"):
                await test_runs.build_test_images(executor)
        else:
            await test_runs.build_test_images(executor)
        assert events == (
            ["capture", "remove"] if failure == "capture" else ["capture", "persist", "remove"]
        )


@pytest.mark.parametrize(
    "adapter,custom", [(None, False), ("shop-service", True), ("shop-service", False)]
)
async def test_pool_adapter_preserves_unknown_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str | None, custom: bool
) -> None:
    from services import test_admission as admission
    from services import test_service_pool as pool

    repository = tmp_path / "repository"
    (repository / ".git").mkdir(parents=True)
    (repository / "compose.yml").write_text("services: {}")
    directory = tmp_path / "runs" / "run"
    directory.mkdir(parents=True)
    run = TestRun(
        id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        logs="",
        check="unit",
        repository_name="repository",
        profile={"pool_adapter": adapter, "commands": {"unit": "true"}},
    )
    executor = test_runs.ComposeExecutor(run, directory)
    executor.admission = {"slot": 0, "memory": 2048 * MIB}
    config = {
        "services": {
            "app": {
                "environment": {"DATABASE_URL": "postgres://db/test"} if custom else {},
                "depends_on": {"db": {}},
            },
            "db": {"image": "postgres:16-alpine"},
        }
    }
    monkeypatch.setattr(executor, "command", AsyncMock(return_value=json.dumps(config)))
    monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
    monkeypatch.setattr(test_runs, "prepare_local_base_images", AsyncMock())
    monkeypatch.setattr(test_runs, "update_run", AsyncMock())
    monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
    provision = AsyncMock(return_value={"POSTGRES_HOST": "pooled"})
    monkeypatch.setattr(pool, "provision", provision)
    monkeypatch.setattr(pool, "attach_network", AsyncMock())
    monkeypatch.setattr(admission, "runtime", AsyncMock(return_value=2048 * MIB))
    await test_runs.prepare(executor)
    result = json.loads((directory / "compose.json").read_text())
    if adapter is None or custom:
        provision.assert_not_awaited()
        assert "db" in result["services"]
        if custom:
            assert result["services"]["app"]["environment"]["DATABASE_URL"] == "postgres://db/test"
    else:
        provision.assert_awaited_once()
        assert "db" not in result["services"]
