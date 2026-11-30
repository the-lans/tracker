"""Isolation, lifecycle and failure handling of disposable direct-test services."""

from __future__ import annotations

import json
import runpy
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from services import session_test_environment as env
from services.session_heartbeat import beat


class TestDirectEnvironment:
    def test_rejects_unknown_services_before_touching_docker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbidden(*args: str, **kwargs: Any) -> str:
            pytest.fail("Invalid input must not reach Docker")

        monkeypatch.setattr(env, "docker", forbidden)
        with pytest.raises(env.EnvironmentError, match="Choose"):
            env.prepare_environment(uuid.uuid4(), "mysql,production")

    def test_refuses_resources_owned_by_another_task(self, monkeypatch: pytest.MonkeyPatch) -> None:
        info = {"Labels": {env.ENV_LABEL: "1", env.TASK_LABEL: str(uuid.uuid4())}}
        monkeypatch.setattr(env, "docker", lambda *a, **kw: json.dumps([info]))
        with pytest.raises(env.EnvironmentError, match="unrelated"):
            env.inspect_owned("network", "occupied", uuid.uuid4())

    def test_prepares_only_requested_service_in_private_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task_id = uuid.uuid4()
        calls: list[tuple[str, ...]] = []

        def docker(*args: str, **kwargs: Any) -> str:
            calls.append(args)
            return ""

        monkeypatch.setattr(env, "docker", docker)
        monkeypatch.setattr(env, "connect_sessions", lambda task_id: None)
        monkeypatch.setattr(
            env.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a, 0),
        )
        result = env.prepare_environment(task_id, "mysql")
        create = next(call for call in calls if call[:2] == ("network", "create"))
        run = next(call for call in calls if call[0] == "run")
        assert "--internal" in create
        assert "--tmpfs" in run
        assert "--rm" in run
        assert "--memory" in run and "--cpus" in run
        assert not {"-p", "--publish", "-v", "--volume", "--privileged"}.intersection(run)
        assert "mysql:8.0" in run
        assert not any("postgres:" in part or "redis:" in part for part in run)
        assert "test-mysql:3306" in result["environment"]["TEST_MYSQL_DSN"]
        assert "TEST_POSTGRES_DSN" not in result["environment"]

    def test_reuses_running_service_without_resetting_data(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[str, ...]] = []
        monkeypatch.setattr(env, "inspect_owned", lambda *a: {"State": {"Running": True}})
        monkeypatch.setattr(env, "docker", lambda *a, **kw: calls.append(a) or "")
        monkeypatch.setattr(env, "connect_sessions", lambda task_id: None)
        monkeypatch.setattr(
            env.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0)
        )
        env.prepare_environment(uuid.uuid4(), "mysql,mysql")
        assert not calls

    def test_reports_unready_service_instead_of_success(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(env, "inspect_owned", lambda *a: {"State": {"Running": True}})
        monkeypatch.setattr(
            env.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1)
        )
        ticks = iter([0, env.READY_TIMEOUT + 1])
        monkeypatch.setattr(env.time, "monotonic", lambda: next(ticks))
        with pytest.raises(env.EnvironmentError, match="did not become ready"):
            env.prepare_environment(uuid.uuid4(), "mysql")

    def test_cleanup_disconnects_only_own_sessions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        task_id = uuid.uuid4()
        own = f"tracker-session-{task_id}-abc"
        other = f"tracker-session-{uuid.uuid4()}-xyz"
        calls: list[tuple[str, ...]] = []
        info = {"Containers": {"1": {"Name": own}, "2": {"Name": other}}}
        monkeypatch.setattr(
            env, "inspect_owned", lambda kind, *a: info if kind == "network" else {}
        )
        monkeypatch.setattr(env, "docker", lambda *a, **kw: calls.append(a) or "")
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
        calls: list[Any] = []
        monkeypatch.setattr(subprocess, "call", lambda args, **kw: calls.append((args, kw)) or 0)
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
    def test_cleanup_does_not_report_success_when_docker_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            env.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a, 1, "", "Cannot connect to Docker daemon"
            ),
        )
        with pytest.raises(env.EnvironmentError, match="Cannot connect"):
            env.cleanup_environment(uuid.uuid4())

    async def test_orphan_cleanup_preserves_live_tasks(
        self, redis_client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live, dead = uuid.uuid4(), uuid.uuid4()
        await beat(redis_client, live)
        listing = "\n".join([env.network_name(live), env.network_name(dead), "unrelated"])
        monkeypatch.setattr(env, "docker", lambda *a, **kw: listing)
        cleaned: list[uuid.UUID] = []
        monkeypatch.setattr(env, "cleanup_environment", cleaned.append)
        await env.purge_orphaned_environments(redis_client)
        assert cleaned == [dead]
