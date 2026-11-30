"""Task-local disposable databases for direct tests; also usable by the deploy operator."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
import uuid
from threading import Event
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from redis.asyncio import Redis


class ServiceSpec(TypedDict):
    image: str
    memory: str
    environment: dict[str, str]
    tmpfs: str
    health: list[str]
    command: list[str]


PREFIX = "tracker-testenv-"
ENV_LABEL = "tracker.test-environment"
TASK_LABEL = "tracker.task"
PASSWORD = "tracker_test"
SERVICES: dict[str, ServiceSpec] = {
    "mysql": {
        "image": "mysql:8.0",
        "memory": "512m",
        "environment": {
            "MYSQL_ROOT_PASSWORD": PASSWORD,
            "MYSQL_ROOT_HOST": "%",
            "MYSQL_DATABASE": "main",
        },
        "tmpfs": "/var/lib/mysql:rw,size=384m",
        "health": ["mysqladmin", "ping", "--host=127.0.0.1", "--silent"],
        "command": ["--innodb-buffer-pool-size=64M", "--max-connections=40"],
    },
    "postgres": {
        "image": "postgres:16-alpine",
        "memory": "384m",
        "environment": {"POSTGRES_PASSWORD": PASSWORD, "POSTGRES_DB": "tracker_test"},
        "tmpfs": "/var/lib/postgresql/data:rw,size=256m",
        "health": ["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "tracker_test"],
        "command": ["-c", "shared_buffers=32MB", "-c", "max_connections=40"],
    },
    "redis": {
        "image": "redis:7-alpine",
        "memory": "96m",
        "environment": {},
        "tmpfs": "/data:rw,size=32m",
        "health": ["redis-cli", "ping"],
        "command": ["redis-server", "--save", "", "--appendonly", "no", "--maxmemory", "48mb"],
    },
}
COMMAND_TIMEOUT = 180
READY_TIMEOUT = 120


class EnvironmentError(RuntimeError):
    """An isolated test environment could not be prepared or removed."""


def docker(*args: str, required: bool = True) -> str:
    try:
        result = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EnvironmentError(f"Docker {args[0]} unavailable or timed out") from exc
    if result.returncode:
        missing = ("No such", "not found", "is not connected")
        if not required and any(text in result.stderr for text in missing):
            return ""
        # Do not echo Docker arguments or configuration: future credentials may be sensitive.
        raise EnvironmentError(f"Docker {args[0]} failed: {result.stderr.strip()[:500]}")
    return result.stdout.strip()


def network_name(task_id: uuid.UUID) -> str:
    return f"{PREFIX}{task_id.hex}"


def inspect_owned(kind: str, name: str, task_id: uuid.UUID) -> dict[str, Any] | None:
    raw = docker(kind, "inspect", name, required=False)
    if not raw:
        return None
    info: dict[str, Any] = json.loads(raw)[0]
    labels = info.get("Labels") if kind == "network" else info["Config"].get("Labels")
    if not labels or labels.get(ENV_LABEL) != "1" or labels.get(TASK_LABEL) != str(task_id):
        raise EnvironmentError("Resource name is occupied by an unrelated Docker resource")
    return info


def attached_sessions(task_id: uuid.UUID) -> list[str]:
    raw = docker("ps", "--filter", f"label={TASK_LABEL}={task_id}", "--format", "{{.Names}}")
    return [name for name in raw.splitlines() if name.startswith(f"tracker-session-{task_id}-")]


def connect_sessions(task_id: uuid.UUID, resources: list[tuple[str, str]]) -> None:
    network = network_name(task_id)
    info = inspect_owned("network", network, task_id)
    if info is None:
        return
    attached = {value["Name"] for value in info.get("Containers", {}).values()}
    for name in attached_sessions(task_id):
        if name not in attached:
            resources.append(("connection", name))
            docker("network", "connect", network, name)


def check_cancelled(stop: Event | None) -> None:
    if stop is not None and stop.is_set():
        raise EnvironmentError("Test environment preparation cancelled")


def rollback_environment(task_id: uuid.UUID, resources: list[tuple[str, str]]) -> None:
    errors: list[str] = []
    for kind, name in reversed(resources):
        try:
            if kind == "connection":
                if inspect_owned("network", network_name(task_id), task_id) is not None:
                    docker("network", "disconnect", network_name(task_id), name, required=False)
            elif inspect_owned(kind, name, task_id) is not None:
                if kind == "container":
                    docker("rm", "-f", "-v", name, required=False)
                else:
                    docker("network", "rm", name, required=False)
        except EnvironmentError as error:
            errors.append(str(error))
    if errors:
        raise EnvironmentError("; ".join(errors))


async def run_environment_operation(
    task_id: uuid.UUID,
    services: str | None = None,
) -> dict[str, Any]:
    """Keep the caller's lock until the thread stops, even after repeated cancellation."""
    stop = Event()
    resources: list[tuple[str, str]] = []

    async def rollback() -> dict[str, Any]:
        await asyncio.to_thread(rollback_environment, task_id, resources)
        return {}

    async def operation() -> dict[str, Any]:
        if services is None:
            await asyncio.to_thread(cleanup_environment, task_id)
            return {"cleanup_status": "done"}
        return await asyncio.to_thread(
            prepare_environment,
            task_id,
            services,
            stop=stop,
            resources=resources,
        )

    work = asyncio.create_task(operation())
    cancelled = False
    rolling_back = False
    while True:
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled = True
            stop.set()
            if work.cancelled():
                raise
        except EnvironmentError as error:
            if cancelled:
                # The standalone utility does not import the backend logging stack.
                from app_logging.config import get_logger

                get_logger("session_test_environment").warning(
                    "test_environment_cancelled",
                    task_id=str(task_id),
                    error=str(error),
                )
                raise asyncio.CancelledError from None
            raise
        else:
            if cancelled:
                if services is not None and not rolling_back:
                    # Cancellation can arrive after the final synchronous stop check.
                    rolling_back = True
                    work = asyncio.create_task(rollback())
                    continue
                raise asyncio.CancelledError
            return result


def prepare_environment(
    task_id: uuid.UUID,
    services: str,
    *,
    stop: Event | None = None,
    resources: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    requested = list(dict.fromkeys(part.strip() for part in services.split(",")))
    if not requested or any(name not in SERVICES for name in requested):
        raise EnvironmentError("Choose one or more of: mysql,postgres,redis")
    if resources is None:
        resources = []
    try:
        network = network_name(task_id)
        if inspect_owned("network", network, task_id) is None:
            resources.append(("network", network))
            docker(
                "network",
                "create",
                "--internal",
                "--label",
                f"{ENV_LABEL}=1",
                "--label",
                f"{TASK_LABEL}={task_id}",
                network,
            )
        for service in requested:
            check_cancelled(stop)
            name = f"{network}-{service}"
            spec = SERVICES[service]
            existing = inspect_owned("container", name, task_id)
            if existing is None:
                args = [
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    name,
                    "--network",
                    network,
                    "--network-alias",
                    f"test-{service}",
                    "--label",
                    f"{ENV_LABEL}=1",
                    "--label",
                    f"{TASK_LABEL}={task_id}",
                    "--memory",
                    str(spec["memory"]),
                    "--cpus",
                    "0.5",
                    "--pids-limit",
                    "128",
                    "--security-opt",
                    "no-new-privileges",
                    "--log-opt",
                    "max-size=2m",
                    "--log-opt",
                    "max-file=1",
                    "--tmpfs",
                    str(spec["tmpfs"]),
                ]
                for key, value in spec["environment"].items():
                    args += ["-e", f"{key}={value}"]
                args += [str(spec["image"]), *spec["command"]]
                resources.append(("container", name))
                docker(*args)
            elif not existing["State"]["Running"]:
                raise EnvironmentError(
                    f"Test service {service} is not running; clean up and prepare it again"
                )
            deadline = time.monotonic() + READY_TIMEOUT
            while True:
                check_cancelled(stop)
                try:
                    result = subprocess.run(
                        ["docker", "exec", name, *spec["health"]],
                        capture_output=True,
                        timeout=10,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise EnvironmentError(
                        f"Test service {service} readiness probe failed"
                    ) from exc
                if result.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    raise EnvironmentError(f"Test service {service} did not become ready")
                if stop is None:
                    time.sleep(1)
                else:
                    stop.wait(1)
        check_cancelled(stop)
        connect_sessions(task_id, resources)
        check_cancelled(stop)
    except BaseException as error:
        # Roll back only this attempt, including Ctrl+C in the standalone operator utility.
        try:
            rollback_environment(task_id, resources)
        except EnvironmentError as rollback_error:
            raise EnvironmentError(f"{error}; rollback incomplete: {rollback_error}") from error
        raise
    environment: dict[str, str] = {}
    if "mysql" in requested:
        environment.update(
            TEST_MYSQL_DSN=f"root:{PASSWORD}@tcp(test-mysql:3306)/main?parseTime=true",
            MYSQL_DB_HOST="test-mysql",
            MYSQL_DB_PORT="3306",
            MYSQL_DB_NAME="main",
            MYSQL_DB_USER="root",
            MYSQL_DB_PASSWORD=PASSWORD,
        )
    if "postgres" in requested:
        environment.update(
            TEST_POSTGRES_DSN=f"postgres://postgres:{PASSWORD}@test-postgres:5432/tracker_test?sslmode=disable",
            POSTGRES_HOST="test-postgres",
            POSTGRES_PORT="5432",
            POSTGRES_DB="tracker_test",
            POSTGRES_USER="postgres",
            POSTGRES_PASSWORD=PASSWORD,
        )
    if "redis" in requested:
        environment.update(
            TEST_REDIS_URL="redis://test-redis:6379/15",
            SHOP_TEST_REDIS_URL="redis://test-redis:6379/15",
            REDIS_HOST="test-redis",
            REDIS_PORT="6379",
        )
    return {
        "services": requested,
        "network": network,
        "environment": environment,
        "note": (
            "Export these test-only variables explicitly. Inspect repository-specific settings; "
            "these are not production credentials. Data is ephemeral. "
            "Call cleanup_environment when finished."
        ),
    }


def cleanup_environment(task_id: uuid.UUID) -> None:
    network = network_name(task_id)
    info = inspect_owned("network", network, task_id)
    if info is None:
        return
    for service in SERVICES:
        name = f"{network}-{service}"
        if inspect_owned("container", name, task_id) is not None:
            docker("rm", "-f", "-v", name)
    # Disconnect only this task's session containers. Never detach unknown endpoints.
    for value in info.get("Containers", {}).values():
        name = value["Name"]
        if name.startswith(f"tracker-session-{task_id}-"):
            docker("network", "disconnect", network, name, required=False)
    docker("network", "rm", network)


async def purge_orphaned_environments(redis_client: Redis) -> None:
    from services.distributed_lock import wait_for_lock
    from services.session_heartbeat import is_session_alive

    listing = await asyncio.to_thread(
        docker,
        "network",
        "ls",
        "--filter",
        f"label={ENV_LABEL}=1",
        "--format",
        "{{.Name}}",
    )
    for name in listing.splitlines():
        if not name.startswith(PREFIX):
            continue
        try:
            task_id = uuid.UUID(name.removeprefix(PREFIX))
        except ValueError:
            continue
        async with wait_for_lock(
            redis_client,
            f"test-environment:{task_id}",
            ttl_seconds=900,
            wait_seconds=0,
        ) as locked:
            if locked and not await is_session_alive(redis_client, task_id):
                await run_environment_operation(task_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "cleanup"])
    parser.add_argument("task_id", type=uuid.UUID)
    parser.add_argument("--services", default="mysql")
    options = parser.parse_args()
    if options.action == "prepare":
        print(json.dumps(prepare_environment(options.task_id, options.services)))
    else:
        cleanup_environment(options.task_id)
        print("Test environment removed")
