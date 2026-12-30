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
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from app_logging.config import get_logger
from db.models.settings import SYSTEM_SETTINGS_ROW_ID, SystemSettings
from db.models.test_runs import TestRun
from db.session import async_session_factory
from services import test_build_preparation
from services import test_service_pool as pool
from services.test_container_memory import MemorySnapshotError, read_test_memory
from services.test_container_memory import container_memory as read_container_memory
from services.test_memory_history import BUILD_START_MB, RUN_START_MB
from services.test_resources import MIB
from services.test_run_lock import execution_lock
from services.test_service_pool import Docker, pool_name, read_json, root, write_json

logger = get_logger("test_admission")
CONTROLLER_RESERVE = 384 * MIB
HEADROOM = 128 * MIB
STARTUP_SECONDS = 10
SAMPLE_SECONDS = 5
STARTUP_SAMPLES = 2
HOST_RESERVE = 256 * MIB
AGENT_STARTUP_MEMORY = 512 * MIB
QUEUE_SCAN_LIMIT = 50
MAX_DISK_WAITER_BYPASSES = 3
BYPASS_HISTORY_FILE = "disk-waiter-admissions.json"
RESOURCE_RETRY_SECONDS = 5
EXECUTION_REQUESTED_KEY = "ci_agent_execution_requested"
DEFAULT_APPLICATION_MEMORY_MB = RUN_START_MB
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
    if profile.get("runner_image"):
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
        total += max(
            int(ticket["memory"]),
            int(ticket.get("observed_peak", 0)),
            sum(measured[name] for name in names),
        )
    return total + sum(value for name, value in measured.items() if name not in matched)


@dataclass(frozen=True)
class Policy:
    memory: int = DEFAULT_MEMORY_BUDGET_MB * MIB
    parallel: int = DEFAULT_PARALLEL_RUNS
    disk_build_reserve_gib: int = 3
    disk_critical_gib: int = 5
    disk_recovery_gib: int = 10


async def policy() -> Policy:
    async with async_session_factory() as db:
        settings = await db.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID)
        if settings is None:
            return Policy()
        return Policy(
            settings.test_memory_budget_mb * MIB,
            settings.test_max_parallel_runs,
            settings.disk_build_reserve_gib,
            settings.disk_critical_gib,
            settings.disk_recovery_gib,
        )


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


async def usage(docker: Docker, *, include_agents: bool = True) -> tuple[int, dict[str, int]]:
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
            if row.kind != "agent" or include_agents:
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
        reason = "Повторный замер памяти тестовых контейнеров"
        if isinstance(exc, MemorySnapshotError):
            reason += f": {exc}"
        raise ResourceWait(reason) from exc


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


def phase_estimate(profile: dict[str, Any], *, build: bool) -> dict[str, Any]:
    phase = "build" if build else "run"
    learned = profile.get("memory_history", {}).get("estimates", {}).get(phase)
    floor = (
        BUILD_START_MB
        if build
        else int(profile.get("memory_reservation_mb", DEFAULT_APPLICATION_MEMORY_MB))
    ) * MIB
    if learned:
        return {**learned, "memory": max(floor, int(learned["memory"]))}
    return {
        "memory": floor,
        "source": "profile" if not build and "memory_reservation_mb" in profile else "default",
        "samples": 0,
    }


def required_memory(profile: dict[str, Any], *, build: bool) -> int:
    return int(phase_estimate(profile, build=build)["memory"])


def observe_startup(tickets: dict[str, Any], measured: dict[str, int]) -> bool:
    """Новая фаза должна набрать два разнесённых замера перед следующим допуском."""
    now = time.time()
    pending = False
    for key, ticket in tickets.items():
        if (
            "admitted_at" not in ticket
            or ticket.get("stage") in {"waiting", "cleanup"}
            or ticket.get("kind") in {"agent", "environment"}
        ):
            continue  # Старые tickets совместимы и сохраняют исходный резерв.
        prefix = (
            "tracker-testenv-" if ticket.get("kind") == "environment" else "tracker-check-"
        ) + uuid.UUID(key).hex
        consumed = sum(value for name, value in measured.items() if prefix in name)
        ticket["observed_peak"] = max(ticket.get("observed_peak", 0), consumed)
        present = any(prefix in name for name in measured)
        if present and now - ticket.get("last_sample_at", 0) >= SAMPLE_SECONDS:
            ticket["observed_samples"] = ticket.get("observed_samples", 0) + 1
            ticket["last_sample_at"] = now
        if (
            now - ticket["admitted_at"] < STARTUP_SECONDS
            or ticket.get("observed_samples", 0) < STARTUP_SAMPLES
        ):
            pending = True
    return pending


def begin_stage(ticket: dict[str, Any], stage: str, memory: int) -> None:
    if ticket.get("stage") != stage:
        ticket.update(
            admitted_at=time.time(), observed_samples=0, last_sample_at=0, observed_peak=0
        )
    ticket.update(memory=memory, stage=stage)


def free_memory(
    budget: int, shared: int, tickets: dict[str, Any], measured: dict[str, int], startup: int
) -> tuple[int, int | None]:
    free = budget - CONTROLLER_RESERVE - HEADROOM - shared - committed(tickets, measured) - startup
    host = host_available()
    if host is not None:
        # MemAvailable уже исключает физически занятую память. Вычитаем ещё
        # не материализовавшиеся резервы, чтобы не выдать их нескольким запускам.
        measured_runs = sum(measured.values())
        free = min(free, host - max(0, committed(tickets, measured) - measured_runs) - startup)
    return free, host


async def waiting_candidates(run: TestRun) -> list[Any]:
    if (
        run.status not in {"queued", "agent", "retrying"}
        or run.cancel_requested
        or not getattr(run, "created_at", None)
    ):
        return []
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    sa.select(
                        TestRun.id,
                        TestRun.repository_id,
                        TestRun.profile,
                        TestRun.source,
                        TestRun.check,
                    )
                    .where(
                        TestRun.status == "queued",
                        TestRun.provider == "tracker",
                        TestRun.cancel_requested.is_(False),
                        TestRun.cleanup_status != "failed",
                        TestRun.resource_usage["wait_reason"].as_string().is_not(None),
                        sa.tuple_(TestRun.created_at, TestRun.id) < (run.created_at, run.id),
                    )
                    .order_by(TestRun.created_at, TestRun.id)
                    .limit(QUEUE_SCAN_LIMIT)
                )
            ).all()
        )


def queue_decision(
    *,
    run: TestRun,
    candidates: list[Any],
    tickets: dict[str, Any],
    limits: Policy,
    shared: int,
    measured: dict[str, int],
) -> tuple[str | None, list[str]]:
    # История завершённых допусков + активные резервации. Запрос очереди
    # ничего не списывает; повтор и передача слота не учитываются дважды.
    history = read_json(root() / BYPASS_HISTORY_FILE)
    bypasses: dict[str, set[str]] = {key: set(value) for key, value in history.items()}
    for identifier, ticket in tickets.items():
        for waiter in ticket.get("disk_waiters", []):
            bypasses.setdefault(waiter, set()).add(identifier)
    reservations = sum(t.get("stage") == "build" for t in tickets.values())
    free, _ = free_memory(limits.memory, shared, tickets, measured, reserved_pool(tickets))
    skipped: list[str] = []
    cache_states: dict[uuid.UUID, str] = {}
    for candidate in candidates:
        if str(candidate.id) in tickets:
            continue
        profile = {**candidate.profile, "_check": candidate.check}
        startup = reserved_pool(
            {str(candidate.id): {"slot": 0, "pool_roles": expected_roles(profile)}}
        )
        needed = max(
            required_memory(profile, build=False) + startup,
            required_memory(profile, build=True) if not profile.get("runner_image") else 0,
        )
        if candidate.source == "ci-agent" and not profile.get(EXECUTION_REQUESTED_KEY):
            needed += AGENT_STARTUP_MEMORY
        if needed > free:
            continue
        if not profile.get("runner_image") and run.profile.get("runner_image"):
            reason, _ = build_admission_disk_reason(limits, reservations=reservations)
            reason = reason or test_build_preparation.wait_reason(
                repository_id=getattr(candidate, "repository_id", None),
                run_id=candidate.id,
                tickets=tickets,
                cache_states=cache_states,
            )
            allowed = bypasses.get(str(candidate.id), set())
            if reason and (str(run.id) in allowed or len(allowed) < MAX_DISK_WAITER_BYPASSES):
                skipped.append(str(candidate.id))
                continue
        return f"Ожидание более раннего прогона {candidate.id}", []
    return None, skipped


async def queue_predecessor(run: TestRun, pool_docker: Docker) -> str | None:
    if run.status != "queued" or str(run.id) in read_json(root() / "tickets.json"):
        return None
    candidates = await waiting_candidates(run)
    if not candidates:
        return None
    limits = await policy()
    try:
        shared, measured = await usage(pool_docker, include_agents=False)
        reason, _ = queue_decision(
            run=run,
            candidates=candidates,
            tickets=read_json(root() / "tickets.json"),
            limits=limits,
            shared=shared,
            measured=measured,
        )
        return reason
    except (RuntimeError, OSError, TimeoutError):
        return None  # Реальный допуск безопасно отложит запуск при ошибке замера.


def build_admission_disk_reason(
    limits: Policy, *, reservations: int, update_pressure: bool = False
) -> tuple[str | None, dict[str, Any]]:
    from services.disk_monitor import build_disk_reason

    reason, disk = build_disk_reason(limits, reservations=reservations)
    path = root() / "disk-pressure.json"
    blocked = read_json(path).get("blocked")
    if reason:
        if blocked or update_pressure:
            disk["required_free_bytes"] = max(
                disk.get("required_free_bytes", 0), limits.disk_recovery_gib * 1024**3
            )
        if update_pressure:
            write_json(path, {"blocked": True})
    elif blocked:
        threshold = max(disk.get("required_free_bytes", 0), limits.disk_recovery_gib * 1024**3)
        disk["required_free_bytes"] = threshold
        if any(s["free_bytes"] < threshold for s in disk["filesystems"]):
            reason = "Ожидание восстановления запаса места на диске перед сборкой"
        elif update_pressure:
            write_json(path, {})
    return reason, disk


async def acquire(
    *,
    docker: Docker,
    run_id: uuid.UUID,
    profile: dict[str, Any],
    build: bool,
    limits: Policy | None = None,
    diagnostics: dict[str, Any] | None = None,
    queued_run: TestRun | None = None,
    repository_id: uuid.UUID | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    reason: str | None
    limits = limits or await policy()
    details = diagnostics if diagnostics is not None else {}
    details.update(
        budget_bytes=limits.memory,
        parallel_limit=limits.parallel,
        estimate=phase_estimate(profile, build=build),
    )
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        details["active_runs"] = len(tickets)
        details["reservations"] = [
            {
                "run_id": key,
                "slot": value["slot"],
                "kind": value.get("kind", "run"),
                "stage": value.get("stage"),
                "memory_bytes": value["memory"],
                "age_seconds": max(0, int(time.time() - value["admitted_at"]))
                if value.get("admitted_at")
                else None,
            }
            for key, value in tickets.items()
        ]
        previous = tickets.get(str(run_id))
        handoff = bool(
            previous
            and previous.get("kind") == "agent"
            and not profile.get("_agent")
            and not profile.get("_environment")
        )
        if handoff and previous:
            # Передаём уже занятый слот, сохраняя ранее разрешённый бюджет.
            limits = replace(
                limits, memory=max(limits.memory, int(previous.get("budget", limits.memory)))
            )
            details["budget_bytes"] = limits.memory
        if (
            previous
            and not handoff
            and (
                not profile.get("_environment")
                or int(previous["memory"]) >= required_memory(profile, build=False)
            )
        ):
            return previous, None
        others = {key: value for key, value in tickets.items() if key != str(run_id)}
        if build:
            reason = test_build_preparation.wait_reason(
                repository_id=repository_id,
                run_id=run_id,
                tickets=tickets,
            )
            if reason:
                return None, reason
        if previous is None and len(others) >= limits.parallel:
            return None, "Ожидание свободного слота тестового исполнителя"
        try:
            shared, measured = await usage(docker)
        except (RuntimeError, OSError, TimeoutError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, MemorySnapshotError)
                else "Снимок Docker недоступен; требуется повторный замер"
            )
            details["snapshot_error"] = {"type": type(exc).__name__, "reason": reason}
            logger.debug(
                "test_memory_snapshot_deferred", error_type=type(exc).__name__, reason=reason
            )
            return None, f"Повторный замер памяти тестовых контейнеров: {reason}"
        warming = observe_startup(others, measured)
        tickets.update(others)
        write_json(path, tickets)
        details.update(
            shared_bytes=shared,
            measured_runs_bytes=sum(measured.values()),
            committed_runs_bytes=committed(others, measured),
        )
        if warming:
            return None, "Ожидание первых замеров нового контейнера"
        occupied = {ticket["slot"] for ticket in others.values()}
        slot = int(previous["slot"]) if previous else next(i for i in range(3) if i not in occupied)
        pending = {**tickets, str(run_id): {"slot": slot, "pool_roles": expected_roles(profile)}}
        startup = reserved_pool(others) if build else reserved_pool(pending)
        free, host_free = free_memory(
            limits.memory,
            shared,
            others,
            {n: v for n, v in measured.items() if not (previous and run_id.hex in n)},
            startup,
        )
        details.update(free_bytes=free, host_available_bytes=host_free, startup_bytes=startup)
        required = required_memory(profile, build=False)
        if build:
            # Сборщик удаляется до создания сервисов: резервируем пик фаз, не сумму.
            future = reserved_pool(pending) - reserved_pool(others)
            required = max(required_memory(profile, build=True), required + future)
        if profile.get("_agent"):
            # Агент остаётся жив во время вложенной команды. Допускаем весь
            # следующий шаг заранее, чтобы три малых резерва не создали тупик.
            required += AGENT_STARTUP_MEMORY
        details["required_bytes"] = required
        if required > limits.memory - CONTROLLER_RESERVE - HEADROOM:
            return (
                None,
                "Для одного прогона недостаточно общего бюджета; увеличьте его в администрировании",
            )
        if free < required:
            return None, "Ожидание памяти в общем бюджете тестовой системы или на сервере"
        if build:
            reason, disk = build_admission_disk_reason(
                limits,
                reservations=sum(t.get("stage") == "build" for t in others.values()),
                update_pressure=True,
            )
            details["disk"] = disk
            if reason:
                details["disk_pressure"] = True
                return None, reason
        skipped: list[str] = list(previous.get("disk_waiters", [])) if previous else []
        if queued_run is not None and previous is None:
            reason, skipped = queue_decision(
                run=queued_run,
                candidates=await waiting_candidates(queued_run),
                tickets=tickets,
                limits=limits,
                shared=shared,
                measured=measured,
            )
            if reason:
                return None, reason
        occupied = {ticket["slot"] for ticket in others.values()}
        slot = int(previous["slot"]) if previous else next(i for i in range(3) if i not in occupied)
        ticket = {
            "disk_waiters": skipped,
            "slot": slot,
            "repository_id": str(repository_id) if repository_id is not None else None,
            "budget": limits.memory,
            "memory": required,
            "admitted_at": time.time(),
            "observed_samples": 0,
            "last_sample_at": 0,
            "estimates": {
                phase: phase_estimate(profile, build=phase == "build") for phase in ("build", "run")
            },
            "decision": {
                "free_bytes": free,
                "shared_bytes": shared,
                "host_available_bytes": host_free,
                "startup_bytes": startup,
            },
            "stage": "build" if build else "run",
            "parallel": limits.parallel,
            "pool_roles": expected_roles(profile),
            "kind": (
                "environment"
                if profile.get("_environment")
                else "agent"
                if profile.get("_agent")
                else "run"
            ),
        }
        tickets[str(run_id)] = ticket
        write_json(path, tickets)
        return ticket, None


async def reserve_pool(docker: Docker, run_id: uuid.UUID, roles: list[str]) -> int:
    """Распознанный старый профиль тоже резервирует старт пула до CREATE."""
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        tickets[str(run_id)]["pool_roles"] = roles
        write_json(path, tickets)
    return await runtime(docker, run_id, {})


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
        required = int(
            ticket.get("estimates", {})
            .get("run", {})
            .get("memory", required_memory(profile, build=False))
        )
        # Builder уже удалён. При ожидании не держим резерв несуществующей сборки.
        begin_stage(ticket, "waiting", 0)
        free, _ = free_memory(
            admitted_budget, shared, other_tickets, other_measured, reserved_pool(tickets)
        )
        if free < required:
            write_json(path, tickets)
            raise ResourceWait("Ожидание памяти для запуска приложения после подготовки")
        begin_stage(ticket, "run", required)
        write_json(path, tickets)
        return required


async def build_limit(docker: Docker, run_id: uuid.UUID) -> int:
    limits = await policy()
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        admitted_budget = max(limits.memory, int(tickets[str(run_id)].get("budget", limits.memory)))
        from services.disk_monitor import build_disk_reason

        reason, _ = build_disk_reason(
            limits,
            reservations=sum(
                t.get("stage") == "build" for key, t in tickets.items() if key != str(run_id)
            ),
        )
        if reason:
            raise ResourceWait(reason)
        shared, measured = await safe_usage(docker)
        other_tickets = {k: t for k, t in tickets.items() if k != str(run_id)}
        available, _ = free_memory(
            admitted_budget,
            shared,
            other_tickets,
            {n: v for n, v in measured.items() if run_id.hex not in n},
            reserved_pool(other_tickets),
        )
        ticket = tickets[str(run_id)]
        memory = int(
            ticket.get("estimates", {}).get("build", {}).get("memory", BUILD_START_MB * MIB)
        )
        if available < memory:
            raise ResourceWait("Ожидание памяти для сборки тестового образа")
        begin_stage(ticket, "build", memory)
        write_json(path, tickets)
        return memory


async def mark_cleanup(run_id: uuid.UUID) -> None:
    """Завершаем барьер старта, сохраняя слот, резерв и пик до подтверждения очистки."""
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        ticket = tickets.get(str(run_id))
        if ticket is not None:
            ticket["stage"] = "cleanup"
            write_json(path, tickets)


async def release(run_id: uuid.UUID) -> None:
    async with control_lock():
        path = root() / "tickets.json"
        tickets = read_json(path)
        ticket = tickets.get(str(run_id), {})
        if ticket.get("disk_waiters"):
            history_path = root() / BYPASS_HISTORY_FILE
            history = read_json(history_path)
            for waiter in ticket["disk_waiters"]:
                history[waiter] = sorted({*history.get(waiter, []), str(run_id)})
            # Сначала история, затем удаление резервации: при сбое между
            # записями множество ID не позволит посчитать допуск дважды.
            write_json(history_path, history)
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
