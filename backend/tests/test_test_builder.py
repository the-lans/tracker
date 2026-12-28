"""Rootless transition preserves cleanup and never requests a privileged builder."""

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from services import docker_executor_metrics, test_builder, test_container_memory, test_preflight
from services.test_profile_types import TestProfile as CheckProfile


async def test_rootless_builder_has_fixed_identity_and_no_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = AsyncMock(return_value="")
    monkeypatch.setattr(test_builder, "mapped_mount_args", AsyncMock(return_value=[]))
    run = uuid.uuid4()
    await test_builder.ensure(docker, run, tmp_path)
    launches = [c.args for c in docker.await_args_list if c.args[0] == "run"]
    assert len(launches) == 1
    command = launches[0]
    assert "--privileged" not in command
    assert not any("docker.sock" in value for value in command)
    assert command[command.index("--user") + 1] == "1000:1000"
    assert test_builder.ROOTLESS_IMAGE in command
    registrations = [c.args for c in docker.await_args_list if c.args[:2] == ("buildx", "create")]
    assert registrations[0][-1] == f"docker-container://{test_builder.builder_name(run)}"


async def test_failed_registration_cleans_builder_and_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = False
    calls: list[tuple[str, ...]] = []

    async def docker(*args: str) -> str:
        nonlocal existing
        calls.append(args)
        if args[:2] == ("buildx", "create"):
            raise RuntimeError("registration failed")
        if args[0] == "run":
            existing = True
        if args[0] == "ps":
            return "builder-id" if existing else ""
        if args[:2] == ("network", "ls"):
            return "network-id"
        return ""

    monkeypatch.setattr(test_builder, "mapped_mount_args", AsyncMock(return_value=[]))
    run = uuid.uuid4()
    with pytest.raises(RuntimeError, match="registration failed"):
        await test_builder.ensure(docker, run, tmp_path)
    assert ("rm", "-f", "-v", test_builder.builder_name(run)) in calls
    assert ("network", "rm", test_builder.project(run) + "-build") in calls


async def test_executor_measurements_do_not_start_host_mount_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRACKER_DOCKER_EXECUTOR", "1")
    measure = AsyncMock(return_value={"free_bytes": 1024**3, "free_inodes": 1000})
    monkeypatch.setattr(docker_executor_metrics, "measure", measure)
    docker = AsyncMock()
    await test_preflight.validate_docker_storage(
        docker, cast(CheckProfile, SimpleNamespace(min_free_disk_mb=1, min_free_inodes=1))
    )
    docker.assert_not_awaited()
    measure.assert_awaited_once_with("storage")
    identifier = "a" * 64
    measure.reset_mock()
    measure.return_value = {identifier: {"ram_bytes": 10, "swap_bytes": 2}}
    result = await test_container_memory.container_memory(docker, [identifier])
    assert result[identifier].total_bytes == 12
    docker.assert_not_awaited()
    measure.assert_awaited_once_with("memory", ids=[identifier])


async def test_measurement_client_uses_only_configured_unix_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    monkeypatch.setenv("DOCKER_HOST", "unix:///run/tracker-docker/docker.sock")
    seen: list[tuple[str, str]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"ok": True})

    def transport(*, uds: str) -> httpx.MockTransport:
        assert uds == "/run/tracker-docker/docker.sock"
        return httpx.MockTransport(reply)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
    assert await docker_executor_metrics.measure("storage") == {"ok": True}
    assert await docker_executor_metrics.measure("memory", ids=["a" * 64]) == {"ok": True}
    assert seen == [("GET", "/tracker/storage"), ("POST", "/tracker/memory")]
    monkeypatch.setenv("DOCKER_HOST", "tcp://untrusted:2375")
    with pytest.raises(RuntimeError, match="Unix socket"):
        await docker_executor_metrics.measure("storage")
