"""
Пики, недоступность Docker и диагностика OOM зависимостей.
"""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from services.test_run_metrics import PhaseResources, RunResources, TestRunMonitor


def container(*, running: bool = True, oom: bool = False) -> dict[str, Any]:
    return {
        "id": "a" * 64,
        "name": "/mysql",
        "service": "master_db",
        "memory_limit": 512 * 1024**2,
        "nano_cpus": 250_000_000,
        "pids_limit": 128,
        "state": {
            "Running": running,
            "Status": "running" if running else "exited",
            "ExitCode": 1 if oom else 0,
            "OOMKilled": oom,
            "Health": {"Status": "healthy"},
            "Error": "secret-token",
        },
    }


class TestContainerMetrics:
    async def test_exit_keeps_redacted_evidence(self) -> None:
        row = container()
        memory, cpu = "400MiB / 512MiB", "23.5%"
        calls: list[tuple[str, ...]] = []

        async def docker(*args: str) -> str:
            calls.append(args)
            if args[0] == "ps":
                return str(row["id"])
            if args[0] == "inspect":
                return json.dumps(row)
            if args[0] == "stats":
                return json.dumps(
                    {"ID": row["id"], "MemUsage": memory, "CPUPerc": cpu, "PIDs": "5"}
                )
            return "failure secret-token"

        monitor = TestRunMonitor(uuid.uuid4(), docker, lambda t: t.replace("secret-token", "***"))
        first = await monitor.sample()
        assert first.containers[0].error == "***"
        memory, cpu = "200MiB / 512MiB", "5%"
        await monitor.sample()
        assert monitor.snapshot.containers[0].memory_bytes == 200 * 1024**2
        row = container(running=False, oom=True)
        result = await monitor.finish(failed=True)
        resource = result.containers[0]
        assert resource.memory_bytes is None
        assert resource.memory_peak_bytes == 400 * 1024**2
        assert resource.cpu_peak_percent == 23.5
        assert resource.cpu_limit == 0.25
        assert resource.exit_code == 1 and resource.oom_killed
        assert resource.logs == "failure ***"
        assert result.finalized
        assert all("secret-token" not in str(c) for c in calls)

    async def test_docker_failure(self) -> None:
        async def docker(*args: str) -> str:
            if args[0] == "ps":
                return "a" * 64
            if args[0] == "inspect":
                return json.dumps(container(running=False, oom=True))
            raise RuntimeError("credentials should not appear")

        monitor = TestRunMonitor(uuid.uuid4(), docker, lambda t: t.replace("secret-token", "***"))
        await monitor.sample()
        assert monitor.snapshot.containers[0].oom_killed

        async def unavailable(*args: str) -> str:
            raise RuntimeError("secret")

        monitor.docker = unavailable
        result = await monitor.finish(failed=True)
        assert result.containers[0].oom_killed
        assert result.collection_error
        assert "secret" not in result.model_dump_json()

    async def test_stats_failure_keeps_oom(self) -> None:
        async def docker(*args: str) -> str:
            if args[0] == "ps":
                return "a b"
            if args[0] == "inspect":
                return "\n".join(
                    json.dumps(row)
                    for row in [
                        container(running=False, oom=True),
                        {**container(), "id": "b" * 64},
                    ]
                )
            raise RuntimeError("stats unavailable")

        result = await TestRunMonitor(uuid.uuid4(), docker, lambda t: t).sample()
        assert result.collection_error
        assert result.containers[0].oom_killed

    @pytest.mark.parametrize("value", ["", "not json", "{}"])
    async def test_invalid_inspect(self, value: str) -> None:
        async def docker(*args: str) -> str:
            return "identifier" if args[0] == "ps" else value

        result = await TestRunMonitor(uuid.uuid4(), docker, lambda t: t).sample()
        if value:
            assert result.collection_error

    async def test_success_without_logs(self) -> None:
        async def docker(*args: str) -> str:
            assert args[0] != "logs"
            return ""

        result = await TestRunMonitor(uuid.uuid4(), docker, lambda t: t).finish(failed=False)
        assert result.finalized and not result.containers


class TestDiagnosticFailures:
    async def test_invalid_utf8(self) -> None:
        async def docker(*args: str) -> str:
            if args[0] == "ps":
                return "a"
            if args[0] == "inspect":
                return json.dumps(container(running=False))
            raise UnicodeDecodeError("utf8", b"\xff", 0, 1, "invalid byte")

        result = await TestRunMonitor(uuid.uuid4(), docker, lambda t: t).finish(failed=True)
        assert result.finalized
        assert result.containers[0].logs == "Логи контейнера недоступны"

    async def test_removed_builder_evidence(self) -> None:
        run_id = uuid.uuid4()
        name = f"buildx_buildkit_tracker-check-{run_id.hex}"
        present = True
        calls: list[tuple[str, ...]] = []

        async def docker(*args: str) -> str:
            calls.append(args)
            if args[0] == "ps":
                return "a" if present and args[-1] == f"name=^/{name}$" else ""
            if args[0] == "inspect":
                return json.dumps(
                    {**container(running=False, oom=True), "name": "/" + name, "service": None}
                )
            return "builder failed secret-token"

        monitor = TestRunMonitor(run_id, docker, lambda t: t.replace("secret-token", "***"))
        during = await monitor.capture(failed=True)
        assert not during.finalized
        assert during.containers[0].service == "BuildKit"
        present = False
        result = await monitor.finish(failed=True)
        assert result.containers[0].oom_killed
        assert result.containers[0].logs == "builder failed ***"
        assert result.containers[0].status == "removed"
        assert sum(args[0] == "logs" for args in calls) == 1


class TestSoftMemoryMetrics:
    async def test_ram_swap_peaks_and_budget_are_independent_of_failure(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock

        from services import test_run_metrics as metrics
        from services import test_service_pool as pool
        from services.test_container_memory import MemoryUsage, TestContainerMemory

        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        identity = "a" * 64
        samples = [TestContainerMemory(identity, "mysql", "application", MemoryUsage(100, 200))]
        reader = AsyncMock(side_effect=lambda _: list(samples))
        monkeypatch.setattr(metrics, "read_test_memory", reader)
        row = container()
        row["memory_limit"] = 0

        async def docker(*args: str) -> str:
            if args[0] == "ps":
                return identity
            if args[0] == "inspect":
                return json.dumps(row)
            if args[0] == "stats":
                return json.dumps({"ID": identity, "CPUPerc": "25%", "PIDs": "2"})
            return ""

        monitor = TestRunMonitor(uuid.uuid4(), docker, lambda text: text, budget_bytes=250)
        first = await monitor.sample()
        assert first.collection_error is None
        assert first.containers[0].combined_bytes == 300
        assert first.containers[0].memory_limit_bytes is None
        assert first.system_memory and first.system_memory.budget_exceeded
        # Превышение бюджета не превращается в OOM или провал тестов.
        assert not first.containers[0].oom_killed
        assert first.diagnosis is None
        samples[:] = [TestContainerMemory(identity, "mysql", "application", MemoryUsage(200, 50))]
        second = await monitor.sample()
        resource = second.containers[0]
        assert resource.memory_peak_bytes == 200 and resource.swap_peak_bytes == 200
        assert resource.combined_peak_bytes == 300  # не сумма независимых пиков (400)
        assert second.system_memory and second.system_memory.combined_peak_bytes == 300
        assert not second.system_memory.budget_exceeded
        samples.clear()
        row["state"]["Running"] = False
        final = await monitor.finish(failed=False)
        assert final.containers[0].combined_bytes is None
        assert final.containers[0].combined_peak_bytes == 300

    @pytest.mark.parametrize(
        "status,phase,reason,oom,category",
        [
            ("failed", "tests", None, False, "test_failure"),
            ("ci_error", "tests", "oom_killed", True, "infrastructure"),
            ("ci_error", "build", "oom_killed", True, "infrastructure"),
            ("ci_error", "build", "unknown_exit", False, "build_failure"),
            ("ci_error", "preparation", "executor_error", False, "infrastructure"),
            ("ci_error", "tests", "unknown_exit", False, "unknown"),
            ("check_error", "tests", None, False, "unknown"),
            ("ci_error", "reports", "report_error", False, "infrastructure"),
            ("ci_error", "builder_cleanup", "builder_cleanup_error", False, "infrastructure"),
            ("timed_out", "tests", "timeout", False, "timeout"),
            ("passed", "tests", None, False, "passed"),
        ],
    )
    def test_evidence_based_failure_category(
        self, status: str, phase: str, reason: str | None, oom: bool, category: str
    ) -> None:
        from services.test_run_metrics import diagnose_result

        result = diagnose_result(
            status=status,
            phase=phase,
            exit_code=137 if oom else 1,
            termination_reason=reason,
            oom=oom,
            command_started=True,
        )
        assert result.category == category
        assert result.phase == phase

    @pytest.mark.parametrize("started,category", [(False, "infrastructure"), (None, "unknown")])
    def test_exit_one_without_started_container_is_not_test_failure(
        self, started: bool | None, category: str
    ) -> None:
        from services.test_run_metrics import diagnose_result

        result = diagnose_result(
            status="failed",
            phase="tests",
            exit_code=1,
            termination_reason=None,
            oom=False,
            command_started=started,
        )
        assert result.category == category

    async def test_preparation_build_and_test_durations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services import test_run_metrics as metrics

        clock = [0.0]
        monkeypatch.setattr(metrics, "perf_counter", lambda: clock[0])

        async def docker(*args: str) -> str:
            return ""

        monitor = TestRunMonitor(uuid.uuid4(), docker, lambda text: text)
        clock[0] = 1
        monitor.set_phase("build")
        clock[0] = 3
        monitor.set_phase("tests")
        clock[0] = 7
        result = await monitor.finish(failed=False)
        assert [(phase.phase, phase.duration_seconds) for phase in result.phases] == [
            ("preparation", 1),
            ("build", 2),
            ("tests", 4),
        ]
        assert all(phase.finished_at for phase in result.phases)


class TestMemoryObservations:
    @pytest.mark.parametrize("errors", [0, 1])
    def test_own_phase_peaks_exclude_pool_and_other_runs(self, errors: int) -> None:
        from unittest.mock import AsyncMock

        from services.test_container_memory import MemoryUsage, TestContainerMemory

        run = uuid.uuid4()
        monitor = TestRunMonitor(run, AsyncMock(), lambda text: text)
        monitor.set_phase("build")
        for ram, swap in [(100, 50), (130, 0)]:
            monitor._observe_memory(
                [
                    TestContainerMemory(
                        "b", monitor.builder_name, "application", MemoryUsage(ram, swap)
                    ),
                    TestContainerMemory("p", "pool", "pool", MemoryUsage(900, 0)),
                    TestContainerMemory(
                        "other", "tracker-check-other-run", "application", MemoryUsage(500, 0)
                    ),
                ]
            )
        monitor.snapshot.memory_observations["build"].errors = errors
        monitor.set_phase("builder_cleanup")
        build = monitor.snapshot.memory_observations["build"]
        assert build.samples == 2 and build.complete == (errors == 0)
        assert build.ram_peak_bytes == 130 and build.swap_peak_bytes == 50
        assert build.combined_peak_bytes == 150  # Максимум суммы, не сумма максимумов.
        monitor.set_phase("tests")
        monitor._observe_memory(
            [
                TestContainerMemory(
                    "app", f"tracker-check-{run.hex}-run", "application", MemoryUsage(80, 10)
                )
            ]
        )
        assert monitor.snapshot.memory_observations["run"].combined_peak_bytes == 90
        assert monitor.snapshot.memory_observations["build"] == build


async def test_cpu_throttling_is_stored_in_resource_snapshot() -> None:
    from services.test_container_memory import MemoryUsage, TestContainerMemory

    row = container()

    async def docker(*args: str) -> str:
        return ""

    monitor = TestRunMonitor(uuid.uuid4(), docker, lambda text: text)
    sample = MemoryUsage(
        100, 200, cpu_periods=1000, cpu_throttled_periods=400, cpu_throttled_usec=900000
    )
    monitor._merge_snapshot(
        [row], {}, [TestContainerMemory(row["id"], "mysql", "application", sample)]
    )
    result = monitor.snapshot.containers[0]
    assert result.cpu_periods == 1000
    assert result.cpu_throttled_periods == 400
    assert result.cpu_throttled_usec == 900000


def test_legacy_nano_cpu_metadata_does_not_restore_removed_quota() -> None:
    from datetime import UTC, datetime

    row = {**container(), "cpu_quota": -1}
    result = TestRunMonitor._container(row, {}, datetime.now(UTC))
    assert result.cpu_limit is None


def test_stopped_container_keeps_last_cpu_counters() -> None:
    from datetime import UTC, datetime

    running = TestRunMonitor._container(container(), {}, datetime.now(UTC))
    running.cpu_periods, running.cpu_throttled_periods, running.cpu_throttled_usec = 100, 25, 100000
    stopped = TestRunMonitor._container(container(running=False), {}, datetime.now(UTC))
    TestRunMonitor._carry_evidence(stopped, running)
    assert (stopped.cpu_periods, stopped.cpu_throttled_periods, stopped.cpu_throttled_usec) == (
        100,
        25,
        100000,
    )


@pytest.mark.parametrize(
    "role,label", [("postgres", "PostgreSQL"), ("mysql", "MySQL"), ("redis-1", "Redis")]
)
def test_shared_database_has_component_name(
    role: str, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    monkeypatch.setenv("TRACKER_TEST_POOL_NAME", "tracker-metrics-test")
    row = {
        **container(),
        "name": f"/tracker-metrics-test-{role}",
        "pool": "tracker-metrics-test",
        "service": None,
    }
    result = TestRunMonitor._container(row, {}, datetime.now(UTC))
    assert result.service == label


def test_component_name_requires_own_pool_label(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    monkeypatch.setenv("TRACKER_TEST_POOL_NAME", "tracker-metrics-test")
    row = {**container(), "name": "/tracker-metrics-test-mysql", "pool": "other", "service": None}
    result = TestRunMonitor._container(row, {}, datetime.now(UTC))
    assert result.service == "Подготовка"


class TestRestoredPhaseTime:
    @pytest.mark.parametrize("closed", [False, True])
    def test_accumulated_duration_is_preserved(
        self, monkeypatch: pytest.MonkeyPatch, closed: bool
    ) -> None:
        clock = SimpleNamespace(value=1000.0)
        monkeypatch.setattr("services.test_run_metrics.perf_counter", lambda: clock.value)

        async def unused_docker(*args: str) -> str:
            raise AssertionError("Docker не нужен для восстановления таймера")

        monitor = TestRunMonitor(uuid.uuid4(), unused_docker, lambda value: value)
        snapshot = RunResources(
            phase="tests",
            phases=[
                PhaseResources(
                    phase="tests",
                    started_at=datetime.now(UTC),
                    duration_seconds=1200,
                    finished_at=datetime.now(UTC) if closed else None,
                )
            ],
        )
        monitor.restore_snapshot(snapshot)
        clock.value += 2
        result = monitor.final_snapshot()
        assert result.phases[-1].duration_seconds == (1200 if closed else 1202)
