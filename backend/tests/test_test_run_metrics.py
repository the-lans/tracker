"""
Пики, недоступность Docker и диагностика OOM зависимостей.
"""

import json
import uuid
from typing import Any

import pytest

from services.test_run_metrics import TestRunMonitor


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
