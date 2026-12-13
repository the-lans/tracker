"""
Task-local disposable databases for direct tests; also usable by the deploy operator.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import uuid
from collections.abc import Sequence
from threading import Event
from typing import Any, TypedDict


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
        "memory": "1g",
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
READY_PROBE_TIMEOUT = 10
READY_POLL_SECONDS = 1
ERROR_DETAIL_LIMIT = 500
SERVICE_LOG_TAIL_LINES = 20
SERVICE_CPU_SHARES = "1024"
SERVICE_PIDS_LIMIT = "128"
LOG_MAX_SIZE = "2m"
LOG_MAX_FILES = "1"
LOG_COMPRESS = "false"
DOCKER_MISSING_ERRORS = ("No such", "not found", "is not connected")


class EnvironmentError(RuntimeError):
    """
    An isolated test environment could not be prepared or removed.
    """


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
        if not required and any(text in result.stderr for text in DOCKER_MISSING_ERRORS):
            return ""
        # Do not echo Docker arguments or configuration: future credentials may be sensitive.
        raise EnvironmentError(
            f"Docker {args[0]} failed: {result.stderr.strip()[:ERROR_DETAIL_LIMIT]}"
        )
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


def service_failure(service: str, name: str, detail: str, info: dict[str, Any] | None) -> str:
    """
    Диагностика до очистки: состояние и ограниченный хвост, без Docker Config/Env.
    """
    state = (info or {}).get("State", {})
    details = [detail]
    if info is None:
        details.append("container disappeared")
    else:
        details.append(f"exit_code={state.get('ExitCode')}; oom_killed={state.get('OOMKilled')}")
    try:
        result = subprocess.run(
            ["docker", "logs", "--tail", str(SERVICE_LOG_TAIL_LINES), name],
            capture_output=True,
            text=True,
            timeout=READY_PROBE_TIMEOUT,
        )
        logs = (result.stdout or "") + (result.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        logs = ""
    if logs:
        details.append(logs[-ERROR_DETAIL_LIMIT:])
    message = f"Test service {service}: " + "; ".join(details)
    for value in SERVICES[service]["environment"].values():
        if len(value) >= 4:
            message = message.replace(value, "***")
    return message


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
                    "--cpu-shares",
                    SERVICE_CPU_SHARES,
                    "--pids-limit",
                    SERVICE_PIDS_LIMIT,
                    "--security-opt",
                    "no-new-privileges",
                    "--log-opt",
                    f"max-size={LOG_MAX_SIZE}",
                    "--log-opt",
                    f"max-file={LOG_MAX_FILES}",
                    "--log-opt",
                    f"compress={LOG_COMPRESS}",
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
                        timeout=READY_PROBE_TIMEOUT,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise EnvironmentError(
                        f"Test service {service} readiness probe failed"
                    ) from exc
                if result.returncode == 0:
                    break
                current = inspect_owned("container", name, task_id)
                if current is None or not current.get("State", {}).get("Running", False):
                    raise EnvironmentError(
                        service_failure(service, name, "container stopped", current)
                    )
                if time.monotonic() >= deadline:
                    raise EnvironmentError(
                        service_failure(
                            service,
                            name,
                            "did not become ready",
                            current,
                        )
                    )
                if stop is None:
                    time.sleep(READY_POLL_SECONDS)
                else:
                    stop.wait(READY_POLL_SECONDS)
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
    environment = connection_environment(requested)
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


def connection_environment(requested: Sequence[str]) -> dict[str, str]:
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
    return environment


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
