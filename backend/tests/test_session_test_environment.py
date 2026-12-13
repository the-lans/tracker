"""
Isolation, lifecycle and failure handling of disposable direct-test services.
"""

from __future__ import annotations

import asyncio
import json
import runpy
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from services import session_test_environment as env
from services import session_test_environment_worker as worker
from services.session_heartbeat import beat


@pytest.fixture(autouse=True)
def direct_environment_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
    monkeypatch.setattr(
        "services.test_admission.acquire", AsyncMock(return_value=({"slot": 0}, None))
    )
    monkeypatch.setattr("services.test_admission.release", AsyncMock())


if TYPE_CHECKING:
    from redis.asyncio import Redis


class TestDirectEnvironment:
    def test_invalid_services(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def forbidden(*args: str, **kwargs: Any) -> str:
            pytest.fail("Invalid input must not reach Docker")

        monkeypatch.setattr(env, "docker", forbidden)
        with pytest.raises(env.EnvironmentError, match="Choose"):
            env.prepare_environment(uuid.uuid4(), "mysql,production")

    def test_foreign_resource(self, monkeypatch: pytest.MonkeyPatch) -> None:
        info = {"Labels": {env.ENV_LABEL: "1", env.TASK_LABEL: str(uuid.uuid4())}}
        monkeypatch.setattr(env, "docker", lambda *a, **kw: json.dumps([info]))
        with pytest.raises(env.EnvironmentError, match="unrelated"):
            env.inspect_owned("network", "occupied", uuid.uuid4())

    def test_private_network(self, monkeypatch: pytest.MonkeyPatch) -> None:
        task_id = uuid.uuid4()
        calls: list[tuple[str, ...]] = []

        def docker(*args: str, **kwargs: Any) -> str:
            calls.append(args)
            return ""

        monkeypatch.setattr(env, "docker", docker)
        monkeypatch.setattr(env, "connect_sessions", lambda *args: None)
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a, 0),
        )
        result = env.prepare_environment(task_id, "mysql")
        create = next(call for call in calls if call[:2] == ("network", "create"))
        run = next(call for call in calls if call[0] == "run")
        assert "--internal" in create
        assert "--tmpfs" in run
        # local-драйвер Docker включает сжатие по умолчанию, несовместимое с одним файлом.
        assert "max-file=1" in run
        assert "compress=false" in run
        assert "--rm" not in run
        assert "--memory" in run and "--cpu-shares" in run
        assert "--cpus" not in run
        assert not {"-p", "--publish", "-v", "--volume", "--privileged"}.intersection(run)
        assert "mysql:8.0" in run
        assert not any("postgres:" in part or "redis:" in part for part in run)
        assert run[run.index("--memory") + 1] == "1g"
        assert "test-mysql:3306" in result["environment"]["TEST_MYSQL_DSN"]
        assert "TEST_POSTGRES_DSN" not in result["environment"]

    def test_reuse_service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[str, ...]] = []
        monkeypatch.setattr(env, "inspect_owned", lambda *a: {"State": {"Running": True}})

        def docker(*args: str, **kwargs: Any) -> str:
            calls.append(args)
            return ""

        monkeypatch.setattr(env, "docker", docker)
        monkeypatch.setattr(env, "connect_sessions", lambda *args: None)
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0))
        env.prepare_environment(uuid.uuid4(), "mysql,mysql")
        assert not calls

    def test_unready_service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(env, "inspect_owned", lambda *a: {"State": {"Running": True}})
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1))
        ticks = iter([0, env.READY_TIMEOUT + 1])
        monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
        with pytest.raises(env.EnvironmentError, match="did not become ready"):
            env.prepare_environment(uuid.uuid4(), "mysql")

    @pytest.mark.parametrize("oom", [False, True])
    def test_stopped_service_fails_fast(self, monkeypatch: pytest.MonkeyPatch, oom: bool) -> None:
        task_id = uuid.uuid4()
        probes = 0

        def inspect(kind: str, *args: Any) -> dict[str, Any]:
            nonlocal probes
            if kind == "network":
                return {}
            probes += 1
            return {"State": {"Running": probes == 1, "ExitCode": 137, "OOMKilled": oom}}

        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[1] == "logs":
                return subprocess.CompletedProcess(args, 0, "", "mysqld stopped " + env.PASSWORD)
            return subprocess.CompletedProcess(args, 1, "", "connection refused")

        monkeypatch.setattr(env, "inspect_owned", inspect)
        monkeypatch.setattr(env, "rollback_environment", lambda *a: None)
        monkeypatch.setattr(subprocess, "run", run)
        with pytest.raises(env.EnvironmentError) as error:
            env.prepare_environment(task_id, "mysql")
        message = str(error.value)
        assert "container stopped" in message and "exit_code=137" in message
        assert f"oom_killed={oom}" in message and "mysqld stopped" in message
        assert env.PASSWORD not in message
        assert probes == 2

    def test_logs_timeout_preserves_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def run(*args: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired("docker logs", env.READY_PROBE_TIMEOUT)

        monkeypatch.setattr(subprocess, "run", run)
        message = env.service_failure("mysql", "test", "did not become ready", None)
        assert "did not become ready" in message and "container disappeared" in message

    def test_cleanup_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        task_id = uuid.uuid4()
        own = f"tracker-session-{task_id}-abc"
        other = f"tracker-session-{uuid.uuid4()}-xyz"
        calls: list[tuple[str, ...]] = []
        info = {"Containers": {"1": {"Name": own}, "2": {"Name": other}}}
        monkeypatch.setattr(
            env, "inspect_owned", lambda kind, *a: info if kind == "network" else {}
        )

        def docker(*args: str, **kwargs: Any) -> str:
            calls.append(args)
            return ""

        monkeypatch.setattr(env, "docker", docker)
        env.cleanup_environment(task_id)
        removed = [call[-1] for call in calls if call[:2] == ("rm", "-f")]
        assert len(removed) == len(env.SERVICES)
        assert all(name.startswith(env.network_name(task_id)) for name in removed)
        assert ("network", "disconnect", env.network_name(task_id), own) in calls
        assert not any(other in call for call in calls)
        assert calls[-1] == ("network", "rm", env.network_name(task_id))


class TestPythonPreparation:
    def test_includes_non_default_test_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "pyproject.toml").write_text("[dependency-groups]\ntest = []\n")
        (tmp_path / "uv.lock").write_text("version = 1\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["tracker-prepare-python"])
        calls: list[tuple[list[str], dict[str, Any]]] = []

        def call(args: list[str], **kwargs: Any) -> int:
            calls.append((args, kwargs))
            return 0

        monkeypatch.setattr(subprocess, "call", call)
        script = Path(__file__).resolve().parents[2] / "runners/tracker-session/prepare-python"
        with pytest.raises(SystemExit) as result:
            runpy.run_path(str(script), run_name="__main__")
        assert result.value.code == 0
        assert calls[0][0] == ["uv", "sync", "--locked", "--group", "test"]
        assert calls[0][1]["env"]["UV_PYTHON_DOWNLOADS"] == "never"

    def test_refuses_to_install_without_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        script = Path(__file__).resolve().parents[2] / "runners/tracker-session/prepare-python"
        with pytest.raises(SystemExit, match="uv.lock"):
            runpy.run_path(str(script), run_name="__main__")


class TestEnvironmentFailures:
    def test_cleanup_requires_docker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a, 1, "", "Cannot connect to Docker daemon"
            ),
        )
        with pytest.raises(env.EnvironmentError, match="Cannot connect"):
            env.cleanup_environment(uuid.uuid4())

    async def test_live_task_survives_cleanup(
        self, redis_client: Redis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, dead = uuid.uuid4(), uuid.uuid4()
        await beat(redis_client, live)
        listing = "\n".join([env.network_name(live), env.network_name(dead), "unrelated"])
        monkeypatch.setattr(env, "docker", lambda *a, **kw: listing)
        cleaned: list[uuid.UUID] = []
        monkeypatch.setattr(env, "cleanup_environment", cleaned.append)
        await worker.purge_orphaned_environments(redis_client)
        assert cleaned == [dead]


class TestPreparationRollback:
    @pytest.mark.parametrize("existing", [False, True])
    def test_rollback_scope(self, monkeypatch: pytest.MonkeyPatch, existing: bool) -> None:
        task_id = uuid.uuid4()
        network = env.network_name(task_id)
        containers = {f"{network}-mysql"} if existing else set()
        present = {"network": existing}
        removed: list[str] = []

        def docker(*args: str, **kwargs: Any) -> str:
            if args[1] == "inspect":
                found = present["network"] if args[0] == "network" else args[2] in containers
                if not found:
                    return ""
                labels = {env.ENV_LABEL: "1", env.TASK_LABEL: str(task_id)}
                return json.dumps(
                    [{"Labels": labels, "Config": {"Labels": labels}, "State": {"Running": True}}]
                )
            if args[:2] == ("network", "create"):
                present["network"] = True
            elif args[0] == "run":
                containers.add(args[args.index("--name") + 1])
            elif args[:2] == ("rm", "-f"):
                removed.append(args[-1])
                containers.remove(args[-1])
            elif args[:2] == ("network", "rm"):
                present["network"] = False
            return ""

        monkeypatch.setattr(env, "docker", docker)
        monkeypatch.setattr(env, "READY_TIMEOUT", 0)
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda args, **kw: subprocess.CompletedProcess(
                args, 0 if args[2].endswith("mysql") else 1
            ),
        )
        with pytest.raises(env.EnvironmentError, match="did not become ready"):
            env.prepare_environment(task_id, "mysql,postgres")
        assert containers == ({f"{network}-mysql"} if existing else set())
        assert present["network"] is existing
        assert removed[0] == f"{network}-postgres"
        assert (f"{network}-mysql" in removed) is not existing

    def test_cleanup_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called: list[str] = []
        monkeypatch.setattr(env, "inspect_owned", lambda *a: {})

        def docker(*args: str, **kwargs: Any) -> str:
            called.append(args[-1])
            if args[-1] == "second":
                raise env.EnvironmentError("cleanup failed")
            return ""

        monkeypatch.setattr(env, "docker", docker)
        with pytest.raises(env.EnvironmentError, match="cleanup failed"):
            env.rollback_environment(
                uuid.uuid4(), [("container", "first"), ("container", "second")]
            )
        assert called == ["second", "first"]


class TestOperationCancellation:
    async def test_repeated_cancellation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        entered, finished = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def prepare(
            task_id: uuid.UUID,
            services: str,
            *,
            stop: threading.Event,
            resources: list[tuple[str, str]],
        ) -> dict[str, Any]:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
            assert stop.is_set()
            loop.call_soon_threadsafe(finished.set)
            raise env.EnvironmentError("cancelled")

        monkeypatch.setattr(env, "prepare_environment", prepare)
        work = asyncio.create_task(worker.run_environment_operation(uuid.uuid4(), "mysql"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            work.cancel()
            await asyncio.sleep(0)
            work.cancel()
            await asyncio.sleep(0)
            assert not work.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
        assert finished.is_set()


class TestGoLintCompatibility:
    @pytest.mark.parametrize(
        "config_argument", [[], ["--config=.golangci.yml"], ["-c", ".golangci.yml"]]
    )
    def test_legacy_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_argument: list[str]
    ) -> None:
        original = "linters:\n  enable: [govet, goimports]\nrun:\n  timeout: 5m\n"
        config = tmp_path / ".golangci.yml"
        config.write_text(original)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["golangci-lint", "run", *config_argument, "./..."])

        def migrate(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            copied = Path(args[args.index("--config") + 1])
            assert copied != config
            assert copied.read_text() == original
            (copied.parent / ".golangci.json").write_text(
                json.dumps({"version": "2", "formatters": {"enable": ["goimports"]}})
            )
            return subprocess.CompletedProcess(args, 0, "", "")

        def lint(args: list[str]) -> int:
            assert args[:2] == ["/usr/local/bin/golangci-lint-v2", "run"]
            assert args[args.index("--timeout") + 1] == "5m"
            converted = json.loads(Path(args[args.index("--config") + 1]).read_text())
            assert converted["run"]["relative-path-mode"] == "wd"
            assert converted["formatters"]["enable"] == ["goimports"]
            return 7

        monkeypatch.setattr(subprocess, "run", migrate)
        monkeypatch.setattr(subprocess, "call", lint)
        script = Path(__file__).resolve().parents[2] / "runners/tracker-session/golangci-lint"
        with pytest.raises(SystemExit) as result:
            runpy.run_path(str(script), run_name="__main__")
        assert result.value.code == 7
        assert config.read_text() == original
        assert list(tmp_path.iterdir()) == [config]

    def test_native_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".golangci.yml").write_text('version: "2"\n')
        monkeypatch.chdir(tmp_path)
        args = ["run", "--timeout=2m", "./..."]
        monkeypatch.setattr("sys.argv", ["golangci-lint", *args])
        calls: list[list[str]] = []

        def call(arguments: list[str]) -> int:
            calls.append(arguments)
            return 0

        monkeypatch.setattr(subprocess, "call", call)
        script = Path(__file__).resolve().parents[2] / "runners/tracker-session/golangci-lint"
        with pytest.raises(SystemExit):
            runpy.run_path(str(script), run_name="__main__")
        assert calls == [["/usr/local/bin/golangci-lint-v2", *args]]


class TestLateCancellation:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import AsyncMock

        monkeypatch.setattr(
            "services.test_admission.acquire", AsyncMock(return_value=({"slot": 0}, None))
        )
        monkeypatch.setattr("services.test_admission.release", AsyncMock())

    async def test_late_cancel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        removed: list[tuple[str, str]] = []

        def prepare(
            task_id: uuid.UUID,
            services: str,
            *,
            stop: threading.Event,
            resources: list[tuple[str, str]],
        ) -> dict[str, Any]:
            resources.append(("container", "created-by-this-attempt"))
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
            return {"services": ["mysql"]}

        monkeypatch.setattr(env, "prepare_environment", prepare)
        monkeypatch.setattr(
            env, "rollback_environment", lambda task_id, resources: removed.extend(resources)
        )
        work = asyncio.create_task(worker.run_environment_operation(uuid.uuid4(), "mysql"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            work.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
        assert removed == [("container", "created-by-this-attempt")]
