"""
Общие тестовые СУБД и отдельный Redis для каждого слота исполнения.

Секреты и журнал владения находятся вне снимка, на общем томе исполнителей.
Базы и пользователи SQL изолированы по прогонам; Redis очищается перед
повторным использованием слота, а доступ предыдущего прогона отзывается.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from services.errors import ValidationError
from services.task_workspace import resolve_repos_root
from services.test_resources import memory_bytes

Docker = Callable[..., Awaitable[str]]
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
TOKEN_BYTES = 24
READINESS_ATTEMPTS = 90
READINESS_RETRY_SECONDS = 1
CLEANUP_TIMEOUT_SECONDS = 180
LOCK_RETRY_SECONDS = 0.05
PERSISTENT_SERVICES = ("postgres", "mysql", "redis-0", "redis-1", "redis-2")
POOL_READY_TIMEOUT_SECONDS = 300

LABEL = "tracker.test_pool"
MAX_DJANGO_WORKERS = 32
IMAGES = {"postgres": "postgres:16-alpine", "mysql": "mysql:8.0", "redis": "redis:7-alpine"}
MEMORY = {"postgres": "384m", "mysql": "1g", "redis": "128m"}


def pool_name() -> str:
    name = os.environ.get("TRACKER_TEST_POOL_NAME", "tracker-test-pool")
    if not name or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in name):
        raise ValidationError("Некорректное имя пула тестовых сервисов")
    return name


def root() -> Path:
    path = resolve_repos_root() / ("." + pool_name())
    path.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    return path


@contextmanager
def state_lock() -> Iterator[None]:
    with (root() / "state.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@asynccontextmanager
async def resource_lock(key: str) -> AsyncIterator[None]:
    """Межпроцессная блокировка ресурса без остановки event loop."""
    with (root() / f"{key}.lock").open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_json(path: Path) -> dict[str, Any]:
    try:
        value: dict[str, Any] = json.loads(path.read_text())
        return value
    except FileNotFoundError:
        return {}


def write_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.touch(mode=PRIVATE_FILE_MODE)
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def credentials() -> dict[str, str]:
    with state_lock():
        path = root() / "credentials.json"
        if not path.exists():
            write_json(path, {key: secrets.token_hex(TOKEN_BYTES) for key in ("admin", "redis")})
        return read_json(path)


async def owned(docker: Docker, kind: str, name: str) -> dict[str, Any] | None:
    # ls отличает отсутствие ресурса от недоступного Docker: ошибку демона не скрываем.
    args = [kind, "ls", "-q", "--filter", f"name=^{name}$"]
    if kind == "container":
        args = ["ps", "-aq", "--filter", f"name=^{name}$"]
    if not (await docker(*args)).strip():
        return None
    info: dict[str, Any] = json.loads(await docker(kind, "inspect", name))[0]
    labels = (
        info.get("Config", {}).get("Labels", {}) if kind == "container" else info.get("Labels", {})
    )
    if (labels or {}).get(LABEL) != pool_name():
        raise ValidationError("Имя тестового ресурса занято чужим окружением")
    return info


async def ensure_persistent_services(docker: Docker) -> None:
    """Весь постоянный пул готов до приёма прогонов; данные активных слотов сохраняются."""
    async with asyncio.timeout(POOL_READY_TIMEOUT_SECONDS):
        await ensure_services(docker, list(PERSISTENT_SERVICES))


async def ensure_services(docker: Docker, roles: list[str]) -> None:
    name = pool_name()
    auth = credentials()
    async with resource_lock("pool-network"):
        if await owned(docker, "network", name) is None:
            await docker("network", "create", "--internal", "--label", f"{LABEL}={name}", name)
    for key in roles:
        async with resource_lock(f"service-{key}"):
            await _ensure_service(docker=docker, key=key, name=name, auth=auth)


async def _ensure_service(*, docker: Docker, key: str, name: str, auth: dict[str, str]) -> None:
    role = key.split("-", 1)[0]
    container = f"{name}-{key}"
    info = await owned(docker, "container", container)
    if info is None:
        args = [
            "run",
            "-d",
            "--name",
            container,
            "--label",
            f"{LABEL}={name}",
            "--network",
            name,
            "--memory",
            MEMORY[role],
            "--memory-swap",
            MEMORY[role],
            "--cpu-shares",
            "1024",
            "--pids-limit",
            "128",
            "--restart",
            "unless-stopped",
            "--log-opt",
            "max-size=2m",
            "--log-opt",
            "max-file=1",
            "--log-opt",
            "compress=false",
        ]
        if role in ("postgres", "mysql"):
            volume = container + "-data"
            if await owned(docker, "volume", volume) is None:
                await docker("volume", "create", "--label", f"{LABEL}={name}", volume)
            target = "/var/lib/postgresql/data" if role == "postgres" else "/var/lib/mysql"
            args += ["-v", f"{volume}:{target}"]
        if role == "postgres":
            args += [
                "-e",
                f"POSTGRES_PASSWORD={auth['admin']}",
                IMAGES[role],
                "-c",
                "shared_buffers=32MB",
                "-c",
                "max_connections=60",
            ]
        elif role == "mysql":
            args += [
                "-e",
                f"MYSQL_ROOT_PASSWORD={auth['admin']}",
                IMAGES[role],
                "--innodb-buffer-pool-size=64M",
                "--max-connections=60",
            ]
        else:
            args += [
                IMAGES[role],
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
                "--requirepass",
                auth["admin"],
                "--maxmemory",
                "96mb",
                "--maxmemory-policy",
                "noeviction",
            ]
        await docker(*args)
    elif not info["State"]["Running"]:
        await docker("start", container)
    if info is not None and "HostConfig" in info:
        total = memory_bytes(MEMORY[role])
        config = info["HostConfig"]
        if config.get("Memory") != total or config.get("MemorySwap") != total:
            await docker("update", "--memory", str(total), "--memory-swap", str(total), container)
    if info is not None:
        host = info.get("HostConfig", {})
        if (
            (host.get("NanoCpus", 0) and host.get("CpuQuota", 0) != -1)
            or host.get("CpuQuota", 0) > 0
            or host.get("CpusetCpus")
        ):
            await docker(
                "update",
                "--cpus=0",
                "--cpu-quota=-1",
                "--cpuset-cpus=",
                "--cpu-shares=1024",
                container,
            )
    await _wait_ready(docker=docker, key=key, role=role, container=container, auth=auth)
    with state_lock():
        ready = read_json(root() / "ready.json")
        ready[key] = True
        write_json(root() / "ready.json", ready)


async def _wait_ready(
    *, docker: Docker, key: str, role: str, container: str, auth: dict[str, str]
) -> None:
    for attempt in range(READINESS_ATTEMPTS):
        try:
            if role == "postgres":
                await sql(docker, role, "SELECT 1")
            elif role == "mysql":
                await sql(docker, role, "SELECT 1")
            else:
                # Первый старт: создаём администратора до отключения его
                # пароля у default. При повторном старте он уже существует.
                try:
                    await docker(
                        "exec",
                        "-e",
                        "REDISCLI_AUTH=" + auth["admin"],
                        container,
                        "redis-cli",
                        "--no-auth-warning",
                        "ACL",
                        "SETUSER",
                        "admin",
                        "on",
                        ">" + auth["admin"],
                        "~*",
                        "&*",
                        "+@all",
                    )
                except RuntimeError:
                    pass
                await redis(docker, "PING", slot=int(key.split("-")[1]))
            break
        except RuntimeError:
            if attempt == READINESS_ATTEMPTS - 1:
                raise RuntimeError(f"Тестовый сервис {role} не готов") from None
            await asyncio.sleep(READINESS_RETRY_SECONDS)


async def sql(docker: Docker, role: str, statement: str) -> str:
    if role == "postgres":
        return await docker(
            "exec",
            f"{pool_name()}-postgres",
            "psql",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            statement,
        )
    return await docker(
        "exec",
        f"{pool_name()}-mysql",
        "sh",
        "-c",
        'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -h127.0.0.1 -uroot '
        '--batch --skip-column-names -e "$1"',
        "sh",
        statement,
    )


async def redis(docker: Docker, *args: str, db: int = 0, slot: int = 0) -> str:
    return await docker(
        "exec",
        "-e",
        "REDISCLI_AUTH=" + credentials()["admin"],
        f"{pool_name()}-redis-{slot}",
        "redis-cli",
        "--no-auth-warning",
        "--user",
        "admin",
        "-e",
        "-n",
        str(db),
        *args,
    )


def database_names(run_id: uuid.UUID) -> tuple[str, str, str]:
    name = "r" + run_id.hex[:24]
    return name, "test_" + name, name + "_test"


def lease_path(run_id: uuid.UUID) -> Path:
    return root() / f"run-{run_id}.json"


async def provision(
    docker: Docker, run_id: uuid.UUID, slot: int, roles: list[str], *, django_workers: int = 0
) -> dict[str, str]:
    if not 0 <= django_workers <= MAX_DJANGO_WORKERS:
        raise ValidationError("Для общего пула требуется от 0 до 32 pytest-воркеров")
    async with resource_lock(f"run-{run_id}"):
        return await _provision(docker, run_id, slot, roles, django_workers=django_workers)


async def _provision(
    docker: Docker, run_id: uuid.UUID, slot: int, roles: list[str], *, django_workers: int
) -> dict[str, str]:
    path = lease_path(run_id)
    if path.exists():
        raise ValidationError("Данные предыдущего прогона ещё не очищены")
    name = database_names(run_id)[0]
    password = secrets.token_hex(TOKEN_BYTES)
    keys = [f"redis-{slot}" if role == "redis" else role for role in roles]
    databases = list(database_names(run_id))
    for worker in range(django_workers):
        databases.append(f"test_{name}_gw{worker}")
    state = {
        "roles": roles,
        "slot": slot,
        "password": password,
        "service_keys": keys,
        "databases": databases,
    }
    # Журнал записывается ДО первого CREATE: сбой между командами тоже восстанавливается.
    write_json(path, state)
    await ensure_services(docker, keys)
    values: dict[str, str] = {}
    for role in roles:
        host = f"{pool_name()}-{role}"
        if role == "postgres":
            await sql(docker, role, f"CREATE ROLE {name} LOGIN PASSWORD '{password}'")
            for db in databases:
                await sql(docker, role, f"CREATE DATABASE {db} OWNER {name}")
                await sql(docker, role, f"REVOKE CONNECT ON DATABASE {db} FROM PUBLIC")
            values.update(
                POSTGRES_HOST=host,
                POSTGRES_PORT="5432",
                POSTGRES_USER=name,
                POSTGRES_PASSWORD=password,
                POSTGRES_DB=name,
                TEST_POSTGRES_DSN=f"postgres://{name}:{password}@{host}:5432/{name}?sslmode=disable",
            )
        elif role == "mysql":
            await sql(docker, role, f"CREATE USER '{name}'@'%' IDENTIFIED BY '{password}'")
            for db in databases:
                await sql(docker, role, f"CREATE DATABASE `{db}` CHARACTER SET utf8mb4")
                # '_' и '%' в имени grant иначе являются wildcard.
                escaped = db.replace("_", "\\_")
                await sql(docker, role, f"GRANT ALL ON `{escaped}`.* TO '{name}'@'%'")
            values["TEST_MYSQL_DSN"] = f"{name}:{password}@tcp({host}:3306)/{name}?parseTime=true"
            for prefix in ("MYSQL_DB", "DB_MASTER"):
                values.update(
                    {
                        prefix + "_HOST": host,
                        prefix + "_PORT": "3306",
                        prefix + "_USER": name,
                        prefix + "_PASSWORD": password,
                        prefix + "_NAME": name,
                    }
                )
        else:
            host += f"-{slot}"
            # Один экземпляр на слот: SELECT/FLUSHDB не затрагивают другие прогоны.
            for user in ("default", "runner"):
                await redis(
                    docker,
                    "ACL",
                    "SETUSER",
                    user,
                    "reset",
                    "on",
                    ">" + password,
                    "~*",
                    "&*",
                    "+@all",
                    "-@admin",
                    "-@dangerous",
                    "+flushdb",
                    "+flushall",
                    "+select",
                    "+eval",
                    "+evalsha",
                    "+script|load",
                    "+script|exists",
                    "+client|setname",
                    "+client|setinfo",
                    "+client|id",
                    slot=slot,
                )
            first = 1
            base = f"redis://runner:{password}@{host}:6379/"
            values.update(
                REDIS_HOST=host,
                REDIS_PORT="6379",
                REDIS_USERNAME="runner",
                REDIS_PASSWORD=password,
                APP_NAME=name,
                REDIS_URL=base + str(first),
                TEST_REDIS_URL=base + str(first + 3),
                SHOP_TEST_REDIS_URL=base + str(first + 3),
                CELERY_BROKER_URL=base + str(first),
                CELERY_RESULT_BACKEND=base + str(first + 1),
                RATE_LIMIT_REDIS_URL=base + str(first + 2),
                EXCHANGE_RATE_REDIS_URL=base + str(first + 3),
            )
    return values


async def cleanup(docker: Docker, run_id: uuid.UUID) -> None:
    async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
        async with resource_lock(f"run-{run_id}"):
            await _cleanup(docker, run_id)


async def _cleanup(docker: Docker, run_id: uuid.UUID) -> None:
    path = lease_path(run_id)
    if not path.exists():
        return
    state = read_json(path)
    await detach_network(docker, run_id, state)
    name = database_names(run_id)[0]
    for role in state["roles"]:
        # Если сервис ещё не успел создаться, удалять в нём нечего.
        key = f"redis-{state['slot']}" if role == "redis" else role
        info = await owned(docker, "container", f"{pool_name()}-{key}")
        if info is None:
            volume = f"{pool_name()}-{role}-data"
            if role == "redis" or await owned(docker, "volume", volume) is None:
                continue
            # Контейнер потерян, но его том мог сохранить базы предыдущей попытки.
            await ensure_services(docker, [key])
        elif not info["State"]["Running"]:
            await ensure_services(docker, [key])
        if role == "postgres":
            await sql(
                docker,
                role,
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE usename='{name}' AND pid <> pg_backend_pid()",
            )
            for db in state.get("databases", database_names(run_id)):
                await sql(docker, role, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
                if (
                    await sql(docker, role, f"SELECT datname FROM pg_database WHERE datname='{db}'")
                ).strip():
                    raise RuntimeError("Тестовая база PostgreSQL не удалена")
            await sql(docker, role, f"DROP ROLE IF EXISTS {name}")
            if (
                await sql(docker, role, f"SELECT rolname FROM pg_roles WHERE rolname='{name}'")
            ).strip():
                raise RuntimeError("Тестовый пользователь PostgreSQL не удалён")
        elif role == "mysql":
            # Завершаем оставшиеся подключения только нашего пользователя.
            ids = (
                await sql(
                    docker,
                    role,
                    f"SELECT ID FROM information_schema.PROCESSLIST WHERE USER='{name}'",
                )
            ).split()
            for connection in ids:
                if connection.isdigit():
                    try:
                        await sql(docker, role, "KILL " + connection)
                    except RuntimeError:
                        pass  # соединение могло закрыться самостоятельно
            for db in state.get("databases", database_names(run_id)):
                await sql(docker, role, f"DROP DATABASE IF EXISTS `{db}`")
                if (
                    await sql(
                        docker,
                        role,
                        "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                        f"WHERE SCHEMA_NAME='{db}'",
                    )
                ).strip():
                    raise RuntimeError("Тестовая база MySQL не удалена")
            await sql(docker, role, f"DROP USER IF EXISTS '{name}'@'%'")
            if (
                await sql(docker, role, f"SELECT User FROM mysql.user WHERE User='{name}'")
            ).strip():
                raise RuntimeError("Тестовый пользователь MySQL не удалён")
        else:
            await redis(docker, "FLUSHALL", slot=state["slot"])
            remaining = await redis(docker, "INFO", "keyspace", slot=state["slot"])
            if any(line.startswith("db") for line in remaining.splitlines()):
                raise RuntimeError("Тестовые данные Redis не удалены")
            # Закрываем старые клиенты и отзываем пароль перед переиспользованием.
            for user in ("default", "runner"):
                await redis(docker, "ACL", "SETUSER", user, "off", "resetpass", slot=state["slot"])
                await redis(docker, "CLIENT", "KILL", "USER", user, slot=state["slot"])
    path.unlink()


async def attach_network(docker: Docker, run_id: uuid.UUID, network: str, roles: list[str]) -> None:
    """Приложения разных прогонов не попадают в одну сеть и DNS-пространство."""
    async with resource_lock(f"run-{run_id}"):
        await _attach_network(docker, run_id, network, roles)


async def _attach_network(
    docker: Docker, run_id: uuid.UUID, network: str, roles: list[str]
) -> None:
    path = lease_path(run_id)
    state = read_json(path)
    state["network"] = network
    write_json(path, state)
    existing = (await docker("network", "ls", "-q", "--filter", f"name=^{network}$")).strip()
    if existing:
        info = json.loads(await docker("network", "inspect", network))[0]
        if info.get("Labels", {}).get("tracker.test_run") != str(run_id):
            raise ValidationError("Сеть прогона принадлежит другому окружению")
    else:
        await docker(
            "network",
            "create",
            "--label",
            f"tracker.test_run={run_id}",
            "--label",
            f"com.docker.compose.project=tracker-check-{run_id.hex}",
            network,
        )
    for role in roles:
        key = f"redis-{state['slot']}" if role == "redis" else role
        await docker(
            "network",
            "connect",
            "--alias",
            f"{pool_name()}-{key}",
            network,
            f"{pool_name()}-{key}",
        )


async def detach_network(docker: Docker, run_id: uuid.UUID, state: dict[str, Any]) -> None:
    network = state.get("network")
    if not network:
        return
    if not (await docker("network", "ls", "-q", "--filter", f"name=^{network}$")).strip():
        return
    info = json.loads(await docker("network", "inspect", network))[0]
    if info.get("Labels", {}).get("tracker.test_run") != str(run_id):
        raise ValidationError("Нельзя очищать чужую сеть прогона")
    connected = {row["Name"] for row in (info.get("Containers") or {}).values()}
    for role in state["roles"]:
        key = f"redis-{state['slot']}" if role == "redis" else role
        name = f"{pool_name()}-{key}"
        if name in connected:
            if await owned(docker, "container", name) is None:
                raise ValidationError("Не подтверждён владелец тестового сервиса")
            await docker("network", "disconnect", network, name)
