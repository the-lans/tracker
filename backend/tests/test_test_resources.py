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
from services import docker_mounts, test_admission, test_runs, test_service_pool
from services.errors import ValidationError
from services.local_full_checks import local_profile
from services.test_profile_types import TestProfile as Profile
from services.test_resources import MIB, limit_test_services, memory_bytes
from services.test_resources import TestResourceBudget as Budget
from services.test_run_metrics import RunResources, TestRunMonitor

pytestmark = pytest.mark.usefixtures("repos_root")


class TestResourceBudget:
    @pytest.mark.parametrize("count", [1, 2, 4])
    def test_aggregate_budget(self, count: int) -> None:
        services: dict[str, Any] = {str(n): {} for n in range(count)}
        budget = Budget(memory=1024 * MIB, cpus=1, pids=128)
        limit_test_services(services, budget)
        assert sum(s["mem_limit"] for s in services.values()) <= budget.memory
        assert all("cpus" not in service for service in services.values())
        for service in services.values():
            assert service["scale"] == 1
            assert service["memswap_limit"] >= service["mem_limit"]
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
        assert service["mem_limit"] == service["mem_reservation"] == 64 * MIB
        assert service["memswap_limit"] == 1024 * MIB
        assert "cpus" not in service and service["cpu_shares"] == 1024
        assert service["pids_limit"] == 16
        assert "cpu_quota" not in service and "cpu_period" not in service
        assert service["deploy"]["resources"]["reservations"] == {
            "memory": str(64 * MIB),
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
        assert not any(arg.startswith(("memory=", "memory-swap=")) for arg in create)
        assert "cpu-shares=1024" in create
        assert not any(arg.startswith(("cpu-quota=", "cpu-period=")) for arg in create)
        assert "default-load=true" in create
        assert "--builder" in build
        cleanup.assert_awaited_once_with(
            "buildx", "rm", "--force", test_runs.project_name(executor.run.id)
        )
        assert "max-parallelism = 1" in (tmp_path / "buildkit.toml").read_text()

    def test_legacy_cpu_quota_is_removed(
        self,
    ) -> None:
        services: dict[str, Any] = {"app": {"cpu_quota": 25000, "cpu_period": 100000}}
        limit_test_services(services, Budget(1024 * MIB, 1, 128))
        assert "cpus" not in services["app"]
        assert "cpu_quota" not in services["app"]

    @pytest.mark.parametrize("build_failed", [False, True])
    async def test_cleanup_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        build_failed: bool,
    ) -> None:
        executor = test_runs.ComposeExecutor(TestRun(id=uuid.uuid4(), logs=""), tmp_path)
        monitor = TestRunMonitor(executor.run.id, AsyncMock(return_value=""), lambda text: text)
        executor.resource_monitor = monitor
        monkeypatch.setattr(test_runs, "update_run", AsyncMock())
        command = AsyncMock(
            side_effect=["", RuntimeError("Сбой сборки")] if build_failed else ["", ""]
        )
        monkeypatch.setattr(executor, "command", command)
        monkeypatch.setattr(
            test_runs, "docker_command", AsyncMock(side_effect=RuntimeError("Сбой очистки"))
        )
        with pytest.raises(
            RuntimeError, match="Сбой сборки" if build_failed else "Сбой очистки"
        ) as caught:
            await test_runs.build_test_images(executor)

        if build_failed:
            assert not isinstance(caught.value, test_runs.BuilderCleanupFailed)
            assert monitor.snapshot.phase == "build"
        else:
            assert isinstance(caught.value, test_runs.BuilderCleanupFailed)
            assert isinstance(caught.value.__cause__, RuntimeError)
            assert monitor.snapshot.phase == "builder_cleanup"


class TestRoleBudgets:
    def test_app_unlimited_dependencies_keep_policy(self) -> None:
        services: dict[str, Any] = {
            "app": {},
            "master_db": {"image": "mysql:8.0"},
            "db": {"image": "postgres:16-alpine"},
            "cache": {"image": "redis:7"},
        }
        limit_test_services(services, Budget(2048 * MIB, 1, 128), main_service="app")
        assert {k: v["memswap_limit"] // MIB for k, v in services.items() if k != "app"} == {
            "master_db": 512,
            "db": 256,
            "cache": 64,
        }
        assert all("cpus" not in service for service in services.values())
        assert services["master_db"]["cpu_shares"] == 1024

    def test_lint_has_cpu_budget_without_memory_limit(self) -> None:
        services: dict[str, Any] = {"app": {}}
        limit_test_services(services, Budget(2048 * MIB, 1, 128), main_service="app")
        assert "mem_limit" not in services["app"]
        assert services["app"]["cpu_shares"] == 1024

    def test_smaller_dependency_cap(self) -> None:
        services: dict[str, Any] = {"app": {}, "db": {"image": "postgres:16", "mem_limit": "128m"}}
        limit_test_services(services, Budget(2048 * MIB, 1, 128), main_service="app")
        assert services["db"]["mem_limit"] == 128 * MIB
        assert "mem_limit" not in services["app"]

    def test_estimate_does_not_limit_app_or_dependency_policy(self) -> None:
        services: dict[str, Any] = {"app": {}, "db": {"image": "mysql:8"}}
        limit_test_services(services, Budget(512 * MIB, 1, 128), main_service="app")
        assert "mem_limit" not in services["app"]
        assert services["db"]["mem_limit"] == 512 * MIB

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
    @pytest.mark.parametrize("combined_limit", [False, True])
    async def test_selected_services(
        self,
        repos_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        dependencies: bool,
        combined_limit: bool,
    ) -> None:
        repository = repos_root / "repository"
        (repository / ".git").mkdir(parents=True)
        directory = repos_root / "runs" / "run"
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
                "memory_reservation_mb": 2048,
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
        if combined_limit:
            executor.admission = {"slot": 0, "memory": 2048 * MIB}
            config["services"]["app"].update(mem_limit="128m", memswap_limit="128m")
            monkeypatch.setattr(test_admission, "runtime", AsyncMock(return_value=2048 * MIB))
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
        app = result["services"]["app"]
        assert "mem_limit" not in app and "memswap_limit" not in app
        assert "memory" not in app["deploy"]["resources"]["limits"]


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
        assert "cpus" not in mysql and mysql["cpu_shares"] == 1024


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


class TestCombinedLimits:
    def test_swap_and_repeated_configuration(self) -> None:
        services: dict[str, Any] = {"app": {}}
        budget = Budget(memory=1024 * MIB, cpus=1, pids=128)
        limit_test_services(services, budget)
        limit_test_services(services, budget)
        assert services["app"]["mem_limit"] == 1024 * MIB
        assert services["app"]["memswap_limit"] == 1024 * MIB

    def test_dependency_limits_do_not_shrink_on_repeat(self) -> None:
        services: dict[str, Any] = {"app": {}, "db": {"image": "postgres:16"}}
        budget = Budget(1024 * MIB, 1, 128)
        limit_test_services(services, budget, main_service="app")
        expected = {
            key: (value["mem_limit"], value["memswap_limit"])
            for key, value in services.items()
            if key != "app"
        }
        limit_test_services(services, budget, main_service="app")
        assert expected == {
            key: (value["mem_limit"], value["memswap_limit"])
            for key, value in services.items()
            if key != "app"
        }

    @pytest.mark.parametrize("main", [None, "app"])
    def test_memory_policy_depends_on_selected_app(self, main: str | None) -> None:
        services: dict[str, Any] = {"app": {"mem_limit": "128m", "memswap_limit": "128m"}}
        limit_test_services(services, Budget(1024 * MIB, 1, 128), main_service=main)
        if main:
            assert "memswap_limit" not in services["app"]
        else:
            assert services["app"]["memswap_limit"] == 128 * MIB
            assert services["app"]["mem_limit"] <= 128 * MIB
        limit_test_services(services, Budget(1024 * MIB, 1, 128), main_service=main)
        if main:
            assert "memswap_limit" not in services["app"]
        else:
            assert services["app"]["memswap_limit"] == 128 * MIB


class TestApplicationMemoryPolicy:
    def test_removes_all_memory_limits_but_keeps_cpu_and_isolation(self) -> None:
        app: dict[str, Any] = {
            "mem_limit": "128m",
            "memswap_limit": "256m",
            "mem_reservation": "64m",
            "mem_swappiness": 0,
            "cpus": 0.1,
            "pids_limit": 32,
            "read_only": True,
            "security_opt": ["no-new-privileges:true"],
            "deploy": {
                "resources": {
                    "limits": {"memory": "128m", "cpus": "0.1"},
                    "reservations": {"memory": "64m", "cpus": "0.05"},
                }
            },
        }
        for _ in range(2):
            limit_test_services({"app": app}, Budget(768 * MIB, 1, 128), main_service="app")
            assert not (
                {"mem_limit", "memswap_limit", "mem_reservation", "mem_swappiness"} & app.keys()
            )
            assert "memory" not in app["deploy"]["resources"]["limits"]
            assert "memory" not in app["deploy"]["resources"]["reservations"]
            assert "cpus" not in app and app["pids_limit"] == 32
            assert app["read_only"] and app["security_opt"] == ["no-new-privileges:true"]


class TestComposeEnvironment:
    @pytest.mark.parametrize(
        "adapter,custom,legacy",
        [
            (None, False, False),
            ("shop-service", True, False),
            ("shop-service", False, False),
            ("master-api", False, False),
            ("generic", False, False),
            (None, False, True),
            (None, True, True),
        ],
    )
    @pytest.mark.parametrize("named_volume", [False, True])
    @pytest.mark.parametrize("check", ["unit", "focused", "lint"])
    async def test_connections(
        self,
        *,
        repos_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        adapter: str | None,
        custom: bool,
        legacy: bool,
        named_volume: bool,
        check: str,
    ) -> None:
        repository = repos_root / "repository"
        (repository / ".git").mkdir(parents=True)
        (repository / "compose.yml").write_text("services: {}")
        if legacy:
            settings = repository / "app/shop_service/settings.py"
            settings.parent.mkdir(parents=True)
            settings.touch()
        directory = repos_root / "runs" / "run"
        directory.mkdir(parents=True)
        run = TestRun(
            id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            logs="",
            check=check,
            repository_name="repository",
            profile={
                "pool_adapter": adapter,
                "commands": {check: "true"},
                "environment": {"PYTEST_WORKERS": "4", "PYTEST_ADDOPTS": "--maxfail=1"},
                "start_dependencies": {check: True},
            },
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
        mount = (
            docker_mounts.RootMount("volume", "tracker_task_repos", str(repos_root))
            if named_volume
            else None
        )
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=mount))
        monkeypatch.setattr(docker_mounts, "resolve_root_mount", AsyncMock(return_value=mount))
        monkeypatch.setattr(test_runs, "prepare_local_base_images", AsyncMock())
        monkeypatch.setattr(test_runs, "update_run", AsyncMock())
        monkeypatch.setattr(test_service_pool, "resolve_repos_root", lambda: repos_root)
        provision = AsyncMock(return_value={"POSTGRES_HOST": "pooled"})
        monkeypatch.setattr(test_service_pool, "provision", provision)
        monkeypatch.setattr(test_service_pool, "attach_network", AsyncMock())
        monkeypatch.setattr(test_admission, "runtime", AsyncMock(return_value=2048 * MIB))
        monkeypatch.setattr(test_admission, "reserve_pool", AsyncMock(return_value=2048 * MIB))
        await test_runs.prepare(executor)
        result = json.loads((directory / "compose.json").read_text())
        assert executor.pytest_reporter
        reporter = next(
            volume
            for volume in result["services"]["app"]["volumes"]
            if volume["target"] == "/opt/tracker-pytest"
        )
        assert reporter["read_only"] is True
        if named_volume:
            assert reporter["type"] == "volume"
            assert result["volumes"][reporter["source"]] == {
                "external": True,
                "name": "tracker_task_repos",
            }
            assert reporter["volume"]["subpath"] == "runs/run/pytest-reporter"
        else:
            assert reporter["type"] == "bind"
        provision.assert_not_awaited()
        assert "db" in result["services"]
        environment = result["services"]["app"]["environment"]
        if custom:
            assert environment["DATABASE_URL"] == "postgres://db/test"
        assert environment["PYTEST_WORKERS"] == "4"
        assert environment["PYTEST_ADDOPTS"] == "--maxfail=1"


class TestSessionServices:
    async def test_pool_opt_out(
        self,
        repos_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repository = repos_root / "repository"
        (repository / ".git").mkdir(parents=True)
        directory = repos_root / "runs" / "run"
        directory.mkdir(parents=True)
        settings = Profile.model_validate(
            {
                "local_runner": "session",
                "pool_adapter": "generic",
                "shared_services": False,
                "services": ["redis"],
                "commands": {"unit": "redis-cli ACL LIST", "lint": "true"},
            }
        )
        run = TestRun(
            id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            repository_name="repository",
            check="unit_lint",
            logs="",
            profile=local_profile(settings, "unit_lint").model_dump(),
        )
        executor = test_runs.ComposeExecutor(run, directory)
        executor.admission = {"slot": 0, "memory": 2048 * MIB}
        monkeypatch.setattr(executor, "command", AsyncMock(return_value=""))
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        monkeypatch.setattr(docker_mounts, "resolve_root_mount", AsyncMock(return_value=None))
        monkeypatch.setattr(test_admission, "runtime", AsyncMock(return_value=2048 * MIB))
        provision = AsyncMock(side_effect=AssertionError("Пул отключён пользователем"))
        monkeypatch.setattr(test_service_pool, "provision", provision)
        await test_runs.prepare(executor)
        config = json.loads((directory / "compose.json").read_text())
        provision.assert_not_awaited()
        assert run.profile["shared_services"] is False
        assert set(config["services"]) == {"app", "test-redis"}
        assert config["services"]["app"]["depends_on"] == {
            "test-redis": {"condition": "service_healthy"}
        }
        assert "test-redis" in config["services"]["app"]["environment"]["TEST_REDIS_URL"]
