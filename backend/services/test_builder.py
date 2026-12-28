"""Rootless BuildKit for executors that have no direct Docker socket."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from services.docker_mounts import mapped_mount_args
from services.task_workspace import resolve_repos_root

ROOTLESS_IMAGE = (
    "moby/buildkit@sha256:0d706fe3ed5604c894881c3c2b15a15f786f90520c3e40d3954b93c03db52585"
)
Docker = Callable[..., Awaitable[str]]


def enabled() -> bool:
    return os.environ.get("TRACKER_DOCKER_EXECUTOR") == "1"


def builder_name(run_id: uuid.UUID) -> str:
    return f"buildx_buildkit_tracker-check-{run_id.hex}0"


def project(run_id: uuid.UUID) -> str:
    return f"tracker-check-{run_id.hex}"


async def ensure(docker: Docker, run_id: uuid.UUID, directory: Path) -> None:
    name = builder_name(run_id)
    if await docker("ps", "-aq", "--filter", f"name=^{name}$"):
        return
    network = project(run_id) + "-build"
    if not await docker("network", "ls", "-q", "--filter", f"name=^{network}$"):
        await docker(
            "network",
            "create",
            "--label",
            f"tracker.test_run={run_id}",
            "--label",
            f"com.docker.compose.project={project(run_id)}",
            network,
        )
    config = directory / "buildkit.toml"
    config.write_text("[worker.oci]\n  max-parallelism = 1\n")
    config.chmod(0o644)
    await docker(
        "run",
        "-d",
        "--name",
        name,
        "--label",
        f"tracker.test_builder={run_id}",
        "--label",
        f"tracker.test_run={run_id}",
        "--user",
        "1000:1000",
        "--network",
        network,
        "--security-opt",
        "seccomp=unconfined",
        "--security-opt",
        "systempaths=unconfined",
        "--pids-limit",
        "512",
        *await mapped_mount_args(
            directory, resolve_repos_root(), Path("/etc/tracker-buildkit"), readonly=True
        ),
        ROOTLESS_IMAGE,
        "--config",
        "/etc/tracker-buildkit/buildkit.toml",
    )
    try:
        for attempt in range(60):
            try:
                await docker("exec", name, "buildctl", "debug", "workers")
                break
            except RuntimeError:
                if attempt == 59:
                    raise
                await asyncio.sleep(0.5)
        await docker(
            "buildx",
            "create",
            "--name",
            project(run_id),
            "--node",
            project(run_id),
            "--driver",
            "remote",
            "--driver-opt",
            "default-load=true",
            f"docker-container://{name}",
        )
    except BaseException:
        await cleanup(docker, run_id)
        raise


async def cleanup(docker: Docker, run_id: uuid.UUID) -> None:
    name = builder_name(run_id)
    if await docker("ps", "-aq", "--filter", f"name=^{name}$"):
        await docker("rm", "-f", "-v", name)
    network = project(run_id) + "-build"
    if await docker("network", "ls", "-q", "--filter", f"name=^{network}$"):
        await docker("network", "rm", network)
