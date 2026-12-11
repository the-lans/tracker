"""
Общий допуск по памяти: очередь не занимает процессы ожиданием ресурсов.

Долговечные резервации освобождает подтверждённая очистка, не TTL. Это
исключает повторное использование Redis DB после аварии исполнителя.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from app_logging.config import get_logger
from db.models.settings import SYSTEM_SETTINGS_ROW_ID, SystemSettings
from db.models.test_runs import TestRun
from db.session import async_session_factory
from services import test_service_pool as pool
from services.test_container_memory import container_memory as read_container_memory
from services.test_container_memory import read_test_memory
from services.test_resources import MIB
from services.test_run_lock import execution_lock
from services.test_service_pool import Docker, pool_name, read_json, root, write_json

logger = get_logger("test_admission")
CONTROLLER_RESERVE = 384 * MIB
HEADROOM = 128 * MIB
MIN_BUILD_MEMORY = 1536 * MIB
MAX_BUILD_MEMORY = 2048 * MIB
HOST_RESERVE = 256 * MIB
DEFAULT_APPLICATION_MEMORY_MB = 768
DEFAULT_MEMORY_BUDGET_MB = 3072
DEFAULT_PARALLEL_RUNS = 3
LOCK_RETRY_SECONDS = 0.1
POOL_STARTUP = {"postgres": 384 * MIB, "mysql": 1024 * MIB, "redis": 128 * MIB}


class ResourceWait(RuntimeError):
    """Требуется повторный допуск, а не ошибка проверки."""


def expected_roles(profile: dict[str, Any]) -> list[str]:
    check = profile.get("_check")
    if check and not profile.get("start_dependencies", {}).get(check, check != "lint"):
        return []
    if not profile.get("shared_services", True):
        return []
    adapter = profile.get("pool_adapter")
    if adapter == "shop-service":
        return ["postgres", "mysql", "redis"]
    if adapter == "master-api":
        return ["mysql", "redis"]
    if adapter == "generic" or profile.get("runner_image"):
        return list(profile.get("services", []))
    return []


def reserved_pool(tickets: dict[str, Any]) -> int:
    ready = read_json(root() / "ready.json")
    roles = set()
    for t in tickets.values():
        for role in t.get("pool_roles", []):
            roles.add(f"redis-{t['slot']}" if role == "redis" else role)
    return sum(POOL_STARTUP[role.split("-")[0]] for role in roles if not ready.get(role))


def committed(tickets: dict[str, Any], measured: dict[str, int]) -> int:
    total = 0
    matched = set()
    for key, ticket in tickets.items():
        prefix = (
            "tracker-testenv-" if ticket.get("kind") == "environment" else "tracker-check-"
        ) + uuid.UUID(key).hex
        names = {name for name in measured if prefix in name}
        matched.update(names)
        total += max(int(ticket["memory"]), sum(measured[name] for name in names))
    return total + sum(value for name, value in measured.items() if name not in matched)


@dataclass(frozen=True)
class Policy:
    memory: int = DEFAULT_MEMORY_BUDGET_MB * MIB
    parallel: int = DEFAULT_PARALLEL_RUNS


async def policy() -> Policy:
    async with async_session_factory() as db:
        settings = await db.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID)
        if settings is None:
            return Policy()
        return Policy(settings.test_memory_budget_mb * MIB, settings.test_max_parallel_runs)


@asynccontextmanager
async def control_lock() -> AsyncIterator[None]:
    with (root() / "admission.lock").open("a") as handle:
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


async def usage(docker: Docker) -> tuple[int, dict[str, int]]:
    snapshot = await read_test_memory(docker)
    shared = 0
    runs: dict[str, int] = {}
    observed = set()
    for row in snapshot:
        observed.add(row.name)
        consumed = row.memory.total_bytes
        if row.kind == "worker":
            # Минимальный резерв исполнителя учитывается отдельно.
            shared += max(0, consumed - CONTROLLER_RESERVE)
        elif row.kind in {"pool", "agent"}:
            shared += consumed
        else:
            runs[row.name] = consumed
    with pool.state_lock():
        ready = read_json(root() / "ready.json")
        current = {key: value for key, value in ready.items() if f"{pool_name()}-{key}" in observed}
        if current != ready:
            write_json(root() / "ready.json", current)
    return shared, runs


async def safe_usage(docker: Docker) -> tuple[int, dict[str, int]]:
    try:
        return await usage(docker)
    except (RuntimeError, OSError, TimeoutError) as exc:
        raise ResourceWait("Повторный замер памяти тестовых контейнеров") from exc


async def container_memory(docker: Docker, ids: list[str]) -> dict[str, int]:
    """Совместимый интерфейс для учёта суммарной RAM + swap."""
    return {
        key: value.total_bytes for key, value in (await read_container_memory(docker, ids)).items()
    }


def host_available() -> int | None:
    # Общий ресурс сервера: доступная RAM и свободный swap, с резервом для ОС.
    source = Path("/proc/meminfo")
    if not source.exists():
        return None  # локальная проверка на macOS; бюджет Docker всё равно учитывается
    values = {
        line.split(":", 1)[0]: int(line.split()[1]) * 1024
        for line in source.read_text().splitlines()
        if line.startswith(("MemAvailable:", "SwapFree:"))
    }
    if "MemAvailable" not in values:
        raise RuntimeError("Не удалось определить доступную память сервера")
    return max(0, values["MemAvailable"] + values.get("SwapFree", 0) - HOST_RESERVE)


def required_memory(profile: dict[str, Any], *, build: bool) -> int:
    if build:
        return MIN_BUILD_MEMORY
    return int(profile.get("memory_reservation_mb", DEFAULT_APPLICATION_MEMORY_MB)) * MIB


async def acquire(
    docker: Docker,
    run_id: uuid.UUID,
    profile: dict[str, Any],
    *,
    build: bool,
    limits: Policy | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    limits = limits or await policy()
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        previous = tickets.get(str(run_id))
        if previous and (
            not profile.get("_environment")
            or int(previous["memory"]) >= required_memory(profile, build=False)
        ):
            return previous, None
        others = {key: value for key, value in tickets.items() if key != str(run_id)}
        if len(others) >= limits.parallel:
            return None, "Ожидание свободного слота тестового исполнителя"
        try:
            shared, measured = await usage(docker)
        except (RuntimeError, OSError, TimeoutError) as exc:
            logger.warning("test_memory_snapshot_deferred", error_type=type(exc).__name__)
            return None, "Повторный замер памяти тестовых контейнеров"
        occupied = {ticket["slot"] for ticket in others.values()}
        slot = int(previous["slot"]) if previous else next(i for i in range(3) if i not in occupied)
        pending = {**tickets, str(run_id): {"slot": slot, "pool_roles": expected_roles(profile)}}
        startup = reserved_pool(others) if build else reserved_pool(pending)
        free = (
            limits.memory
            - CONTROLLER_RESERVE
            - HEADROOM
            - shared
            - committed(
                others, {n: v for n, v in measured.items() if not (previous and run_id.hex in n)}
            )
            - startup
        )
        host_free = host_available()
        if host_free is not None:
            free = min(free, host_free)
        required = required_memory(profile, build=False)
        if build:
            # Сборщик удаляется до создания сервисов: резервируем пик фаз, не сумму.
            future = reserved_pool(pending) - reserved_pool(others)
            required = max(required_memory(profile, build=True), required + future)
        if required > limits.memory - CONTROLLER_RESERVE - HEADROOM:
            return (
                None,
                "Для одного прогона недостаточно общего бюджета; увеличьте его в администрировании",
            )
        if free < required:
            return None, "Ожидание памяти в общем бюджете тестовой системы или на сервере"
        occupied = {ticket["slot"] for ticket in others.values()}
        slot = int(previous["slot"]) if previous else next(i for i in range(3) if i not in occupied)
        ticket = {
            "slot": slot,
            "budget": limits.memory,
            "memory": min(MAX_BUILD_MEMORY, free) if build else required,
            "stage": "build" if build else "run",
            "parallel": limits.parallel,
            "pool_roles": expected_roles(profile),
            "kind": "environment" if profile.get("_environment") else "run",
        }
        tickets[str(run_id)] = ticket
        write_json(path, tickets)
        return ticket, None


async def runtime(docker: Docker, run_id: uuid.UUID, profile: dict[str, Any]) -> int:
    """Проверка допуска фазы run; оценка не становится лимитом Docker."""
    limits = await policy()
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        ticket = tickets[str(run_id)]
        # Уменьшение настройки не отменяет уже допущенный прогон.
        admitted_budget = max(limits.memory, int(ticket.get("budget", limits.memory)))
        shared, measured = await safe_usage(docker)
        other_tickets = {k: t for k, t in tickets.items() if k != str(run_id)}
        # Не считаем собственное приложение второй раз при переходе фазы.
        prefix = "tracker-check-" + run_id.hex
        other_measured = {n: v for n, v in measured.items() if prefix not in n}
        other = committed(other_tickets, other_measured)
        free = (
            admitted_budget
            - CONTROLLER_RESERVE
            - HEADROOM
            - shared
            - other
            - reserved_pool(tickets)
        )
        required = required_memory(profile, build=False)
        if free < required:
            raise ResourceWait("Ожидание памяти для запуска приложения после подготовки")
        ticket.update(memory=required, stage="run")
        write_json(path, tickets)
        return required


async def build_limit(docker: Docker, run_id: uuid.UUID) -> int:
    limits = await policy()
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        admitted_budget = max(limits.memory, int(tickets[str(run_id)].get("budget", limits.memory)))
        shared, measured = await safe_usage(docker)
        other_tickets = {k: t for k, t in tickets.items() if k != str(run_id)}
        other = committed(other_tickets, {n: v for n, v in measured.items() if run_id.hex not in n})
        available = (
            admitted_budget
            - CONTROLLER_RESERVE
            - HEADROOM
            - shared
            - other
            - reserved_pool(other_tickets)
        )
        if available < MIN_BUILD_MEMORY:
            raise ResourceWait("Ожидание памяти для сборки тестового образа")
        memory = min(MAX_BUILD_MEMORY, available)
        tickets[str(run_id)]["memory"] = memory
        write_json(path, tickets)
        return memory


async def release(run_id: uuid.UUID) -> None:
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        tickets.pop(str(run_id), None)
        write_json(path, tickets)


async def recover_orphans(docker: Docker) -> None:
    """Удалённая задача не должна навсегда занимать слот и сохранять тестовые данные."""

    async with control_lock():
        tickets = read_json(root() / "tickets.json")
    if not tickets:
        return
    ids = {uuid.UUID(value) for value in tickets}
    async with async_session_factory() as db:
        existing = set((await db.scalars(sa.select(TestRun.id).where(TestRun.id.in_(ids)))).all())
    for run_id in ids - existing:
        if tickets[str(run_id)].get("kind") == "environment":
            continue  # окружения задач восстанавливает их штатный уборщик
        try:
            await _recover_orphan(docker, run_id, tickets)
        except (RuntimeError, OSError, TimeoutError, ValueError):
            logger.warning("test_orphan_cleanup_failed", run_id=str(run_id))


async def _recover_orphan(docker: Docker, run_id: uuid.UUID, tickets: dict[str, Any]) -> None:
    with execution_lock(run_id) as held:
        if not held:
            return
        project = "tracker-check-" + run_id.hex
        containers = []
        for label in ("tracker.test_run", "tracker.test_agent"):
            containers += (await docker("ps", "-aq", "--filter", f"label={label}={run_id}")).split()
        containers += (
            await docker("ps", "-aq", "--filter", f"name=^buildx_buildkit_{project}$")
        ).split()
        if containers:
            await docker("rm", "-f", "-v", *set(containers))
        await pool.cleanup(docker, run_id)
        for kind in ("network", "volume"):
            resources = (
                await docker(
                    kind,
                    "ls",
                    "-q",
                    "--filter",
                    f"label=com.docker.compose.project={project}",
                )
            ).split()
            if kind == "volume":
                resources += (
                    await docker(
                        "volume",
                        "ls",
                        "-q",
                        "--filter",
                        f"name=^buildx_buildkit_{project}_state$",
                    )
                ).split()
            if resources:
                await docker(kind, "rm", *set(resources))
        images = (
            await docker(
                "image",
                "ls",
                "--format",
                "{{.Repository}}:{{.Tag}}",
                "--filter",
                f"reference={project}-*",
            )
        ).split()
        if images:
            await docker("image", "rm", *images)
        with contextlib.suppress(RuntimeError):
            await docker("buildx", "rm", "--force", project)
        directory = tickets[str(run_id)].get("directory")
        if directory:
            target = Path(directory).resolve()
            if target.is_relative_to(root().parent.resolve()) and target.name == str(run_id):
                if target.exists():
                    await asyncio.to_thread(shutil.rmtree, target)
        async with control_lock():
            current = read_json(root() / "tickets.json")
            current.pop(str(run_id), None)
            write_json(root() / "tickets.json", current)
