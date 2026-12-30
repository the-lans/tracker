"""
Регрессии допуска ресурсов и жизненного цикла rootless-сборки.
"""

import contextlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from db.models.test_runs import TestRun as CheckRun
from services import docker_executor_metrics, test_admission, test_builder, test_runs
from services.test_profile_types import TestExecutionProfile as ExecutionProfile


@pytest.fixture(autouse=True)
def executor_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACKER_DOCKER_EXECUTOR", "1")
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/tracker-docker/docker.sock")


class TestMeasurements:
    @pytest.mark.parametrize("status", [403, 409, 503])
    async def test_http_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
    ) -> None:
        monkeypatch.setattr(
            httpx,
            "AsyncHTTPTransport",
            lambda **kwargs: httpx.MockTransport(
                lambda request: httpx.Response(status, text="private-body")
            ),
        )
        identity = "a" * 64
        run = str(uuid.uuid4())
        docker = AsyncMock(
            side_effect=[
                json.dumps(
                    {
                        "id": identity,
                        "name": "tracker-check-test",
                        "pool": "",
                        "run": run,
                        "environment": "",
                        "agent": "",
                        "service": "app",
                    }
                ),
                json.dumps(
                    {
                        "id": identity,
                        "name": "/tracker-check-test",
                        "running": True,
                        "labels": {"tracker.test_run": run},
                    }
                ),
            ]
        )
        with pytest.raises(test_admission.ResourceWait, match=f"HTTP {status}") as caught:
            await test_admission.safe_usage(docker)
        assert "private-body" not in str(caught.value)
        assert caught.value.__cause__ is not None
        if status == 403:
            assert "доступ" in str(caught.value)

    async def test_transport_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("private transport details", request=request)

        monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(fail))
        with pytest.raises(docker_executor_metrics.MeasurementError, match="транспорт") as caught:
            await docker_executor_metrics.measure("memory", ids=["a" * 64])
        assert caught.value.status_code is None
        assert "private transport details" not in str(caught.value)


class TestBuilder:
    async def test_ready_image(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        directory = tmp_path / "task" / ".tracker-test-runs" / str(uuid.uuid4())
        directory.mkdir(parents=True)
        (tmp_path / "task" / "repo" / ".git").mkdir(parents=True)
        run = CheckRun(
            id=uuid.uuid4(),
            repository_name="repo",
            logs="",
            check="unit",
            profile=ExecutionProfile(
                commands={"unit": "true"},
                runner_image="tracker-runner-python:latest",
                shared_services=False,
            ).model_dump(),
        )
        executor = test_runs.ComposeExecutor(run, directory)
        executor.command = AsyncMock()  # type: ignore[method-assign]
        ensure, metadata, build = AsyncMock(), AsyncMock(), AsyncMock()
        monkeypatch.setattr(test_builder, "ensure", ensure)
        monkeypatch.setattr(test_runs, "prepare_local_base_images", metadata)
        monkeypatch.setattr(test_runs, "build_test_images", build)
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        monkeypatch.setattr(
            test_runs,
            "reporter_volume",
            AsyncMock(
                return_value={
                    "type": "bind",
                    "source": str(directory),
                    "target": "/opt/tracker-pytest",
                    "read_only": True,
                }
            ),
        )
        await test_runs.prepare(executor)
        ensure.assert_not_awaited()
        metadata.assert_not_awaited()
        build.assert_not_awaited()

    @pytest.mark.parametrize("fail_metadata", [False, True])
    async def test_builder_lifecycle(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fail_metadata: bool,
    ) -> None:
        run = SimpleNamespace(id=uuid.uuid4())
        manifest = tmp_path / "compose.json"
        manifest.write_text(
            json.dumps({"services": {"app": {"build": {"context": str(tmp_path)}}}})
        )
        events: list[str] = []

        async def admit(*args: object) -> None:
            events.append("admit")

        async def ensure(*args: object) -> None:
            events.append("ensure")

        async def metadata(*args: object, **kwargs: object) -> None:
            assert kwargs["builder"] == test_runs.project_name(run.id)
            events.append("metadata")
            if fail_metadata:
                raise RuntimeError("metadata failed")

        async def cleanup(*args: object, **kwargs: object) -> None:
            events.append("cleanup")

        monkeypatch.setattr(test_admission, "build_limit", admit)
        monkeypatch.setattr(test_builder, "ensure", ensure)
        monkeypatch.setattr(test_runs, "prepare_local_base_images", metadata)
        monkeypatch.setattr(test_runs, "remove_test_builder", cleanup)
        monkeypatch.setattr(
            test_runs, "build_cache", lambda **kwargs: contextlib.nullcontext("cold")
        )
        executor = SimpleNamespace(
            run=run,
            admission={"memory": 1},
            directory=tmp_path,
            resource_monitor=None,
            command=AsyncMock(),
            compose=lambda *args: ["docker", "compose", *args],
        )
        if fail_metadata:
            with pytest.raises(RuntimeError, match="metadata failed"):
                await test_runs.build_test_images(executor)  # type: ignore[arg-type]
        else:
            await test_runs.build_test_images(executor)  # type: ignore[arg-type]
            executor.command.assert_awaited_once()
        assert events == ["admit", "ensure", "metadata", "cleanup"]
