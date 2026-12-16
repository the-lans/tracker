"""
Ограниченные снимки ресурсов и диагностика контейнеров одного прогона.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

from pydantic import BaseModel, Field

from app_logging.config import get_logger
from services.test_container_memory import TestContainerMemory, read_test_memory
from services.test_service_pool import LABEL, lease_path, pool_name, read_json, root

logger = get_logger("test_runs")

DockerCommand = Callable[..., Awaitable[str]]
SAMPLE_INTERVAL_SECONDS = 5
SAMPLING_STOP_TIMEOUT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 8
MAX_CONTAINERS = 32
MAX_LOG_CHARS = 12_000
MAX_LOG_LINES = 100
DIAGNOSTICS_TIMEOUT_SECONDS = 30
BINARY_UNIT_BASE = 1024
DECIMAL_UNIT_BASE = 1000
NANO_CPUS_PER_CORE = 1_000_000_000
_BUILDER_CONTAINER_PREFIX = "buildx_buildkit_tracker-check-"
_BUILDER_SERVICE = "BuildKit"
_REMOVED_STATUS = "removed"
_MEMORY_UNITS = "BKMGT"
_PEAK_FIELDS = ("memory_peak_bytes", "swap_peak_bytes", "combined_peak_bytes", "cpu_peak_percent")
_INSPECT_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},'
    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    f'"pool":{{{{json (index .Config.Labels "{LABEL}")}}}},'
    '"state":{{json .State}},"memory_limit":{{.HostConfig.Memory}},'
    '"nano_cpus":{{.HostConfig.NanoCpus}},"cpu_quota":{{.HostConfig.CpuQuota}},'
    '"cpu_period":{{.HostConfig.CpuPeriod}},"pids_limit":{{json .HostConfig.PidsLimit}}}'
)
_SIZE = re.compile(r"([\d.]+)\s*([KMGT]?i?B)", re.I)


class ContainerResources(BaseModel):
    id: str
    name: str
    service: str
    measured_at: datetime
    status: str
    memory_bytes: int | None = None
    memory_peak_bytes: int | None = None
    memory_limit_bytes: int | None = None
    swap_bytes: int | None = None
    swap_peak_bytes: int | None = None
    combined_bytes: int | None = None
    combined_peak_bytes: int | None = None
    cpu_percent: float | None = None
    cpu_peak_percent: float | None = None
    cpu_limit: float | None = None
    cpu_periods: int | None = None
    cpu_throttled_periods: int | None = None
    cpu_throttled_usec: int | None = None
    pids: int | None = None
    pids_limit: int | None = None
    exit_code: int | None = None
    oom_killed: bool = False
    health: str | None = None
    error: str | None = None
    logs: str | None = None


class MemoryTotals(BaseModel):
    ram_bytes: int = 0
    swap_bytes: int = 0
    combined_bytes: int = 0
    ram_peak_bytes: int = 0
    swap_peak_bytes: int = 0
    combined_peak_bytes: int = 0


class SystemMemoryResources(MemoryTotals):
    measured_at: datetime
    budget_bytes: int | None = None
    budget_exceeded: bool = False
    active_runs: int = 0
    parallel_limit: int = 3
    estimated_runs_bytes: int = 0
    host_available_ram_bytes: int | None = None
    host_free_swap_bytes: int | None = None
    components: dict[str, MemoryTotals] = Field(default_factory=dict)


class MemoryObservation(MemoryTotals):
    errors: int = 0
    oom: bool = False
    samples: int = 0
    measured_at: datetime | None = None
    complete: bool = False


class TestRunDiagnosis(BaseModel):
    category: str
    phase: str
    reason: str
    exit_code: int | None = None


def diagnose_result(
    *,
    status: str,
    phase: str,
    exit_code: int | None,
    termination_reason: str | None,
    oom: bool,
    command_started: bool | None = None,
) -> TestRunDiagnosis:
    if termination_reason == "disk_pressure":
        category, reason = "infrastructure", "Недостаточно места или inode на диске сервера"
    elif oom:
        category, reason = "infrastructure", "Docker подтвердил нехватку памяти (OOM)"
    elif status == "passed":
        category, reason = "passed", "Команда проверки завершилась успешно"
    elif status == "cancelled":
        category, reason = "cancelled", "Прогон остановлен; результат тестов не подтверждён"
    elif status == "timed_out":
        category, reason = "timeout", "Превышен таймаут; это не подтверждает ошибку тестов"
    elif termination_reason == "resource_wait":
        category, reason = "waiting", "Ожидание ресурсов перед выполнением"
    elif termination_reason == "builder_cleanup_error":
        category, reason = "infrastructure", "Сборка завершена; сбой очистки сборщика BuildKit"
    elif termination_reason in {"infrastructure_unavailable", "report_error", "executor_cancelled"}:
        category, reason = "infrastructure", "Сбой инфраструктуры или исполнителя проверки"
    elif status == "failed" and phase == "tests" and command_started is True:
        category, reason = "test_failure", "Команда сообщила о провале проверки согласно профилю"
    elif status == "failed" and phase == "tests" and command_started is False:
        category, reason = (
            "infrastructure",
            "Контейнер проверки не был запущен; тесты не начинались",
        )
    elif phase == "build":
        category, reason = (
            "build_failure",
            "Сборка не завершена; подробная причина в журнале сборки",
        )
    elif phase == "preparation":
        category, reason = "infrastructure", "Окружение не подготовлено; тесты не начинались"
    else:
        category, reason = "unknown", "Причина завершения не подтверждена; проверьте журнал"
    return TestRunDiagnosis(category=category, phase=phase, reason=reason, exit_code=exit_code)


class PhaseResources(BaseModel):
    phase: str
    started_at: datetime
    finished_at: datetime | None = None
    duration_seconds: float = 0


class ExecutorResources(BaseModel):
    container_id: str
    oom_kills_start: int | None = None
    oom_kills: int | None = None
    oom_during_attempt: bool | None = None

    def observe(self, count: int | None) -> None:
        self.oom_kills = count
        self.oom_during_attempt = (
            count > self.oom_kills_start
            if count is not None
            and self.oom_kills_start is not None
            and count >= self.oom_kills_start
            else None
        )


class RunResources(BaseModel):
    executor: ExecutorResources | None = None
    pytest_failures: list[dict[str, str]] = Field(default_factory=list)
    pytest_failure_count: int = 0
    report_diagnostics: list[str] = Field(default_factory=list)
    wait_reason: str | None = None
    admission: dict[str, Any] = Field(default_factory=dict)
    memory_history: dict[str, Any] = Field(default_factory=dict)
    memory_observations: dict[str, MemoryObservation] = Field(default_factory=dict)
    system_memory: SystemMemoryResources | None = None
    phase: str = "preparation"
    phases: list[PhaseResources] = Field(default_factory=list)
    diagnosis: TestRunDiagnosis | None = None

    measured_at: datetime | None = None
    containers: list[ContainerResources] = Field(default_factory=list)
    collection_error: str | None = None
    finalized: bool = False


def _memory_bytes(value: str) -> int | None:
    match = _SIZE.fullmatch(value.strip())
    if match is None:
        return None
    unit = match[2].upper()
    power = _MEMORY_UNITS.index(unit[0]) if unit != "B" else 0
    return int(float(match[1]) * (BINARY_UNIT_BASE if "I" in unit else DECIMAL_UNIT_BASE) ** power)


def _number(value: str) -> float | None:
    try:
        number = float(value.removesuffix("%"))
        return number if 0 <= number < float("inf") else None
    except ValueError:
        return None


async def stop_sampling(
    task: asyncio.Task[None], stopped: asyncio.Event, *, run_id: uuid.UUID
) -> bool:
    stopped.set()
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=SAMPLING_STOP_TIMEOUT_SECONDS)
    if not done:
        task.cancel()
        # Если сторонний вызов задерживает отмену, его поздняя ошибка должна быть прочитана.
        task.add_done_callback(_sampling_result)
        logger.warning("test_metrics_shutdown_timeout", run_id=str(run_id))
        return False
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.warning("test_metrics_sampling_failed", run_id=str(run_id))
    return True


def _sampling_result(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()


class TestRunMonitor:
    __test__ = False

    def __init__(
        self,
        run_id: uuid.UUID,
        docker: DockerCommand,
        redact: Callable[[str], str],
        *,
        budget_bytes: int | None = None,
        parallel_limit: int = 3,
    ) -> None:
        self.budget_bytes = budget_bytes
        self.parallel_limit = parallel_limit
        self.run_id = run_id
        self.docker = docker
        self.redact = redact
        self.snapshot = RunResources(
            phases=[PhaseResources(phase="preparation", started_at=datetime.now(UTC))]
        )
        self._phase_started = perf_counter()
        self._lock = asyncio.Lock()
        self.builder_name = f"{_BUILDER_CONTAINER_PREFIX}{run_id.hex}"

    def restore_snapshot(self, snapshot: RunResources) -> None:
        self.snapshot = snapshot
        self._phase_started = perf_counter() - snapshot.phases[-1].duration_seconds

    def _update_phase_time(self, *, close: bool = False) -> None:
        current = self.snapshot.phases[-1]
        if current.finished_at is None:
            current.duration_seconds = max(0, perf_counter() - self._phase_started)
            if close:
                current.finished_at = datetime.now(UTC)

    def set_phase(self, phase: str) -> None:
        if phase == self.snapshot.phase:
            return
        self._update_phase_time(close=True)
        if self.snapshot.phase == "build" and phase == "builder_cleanup":
            observation = self.snapshot.memory_observations.get("build")
            if observation:
                observation.complete = (
                    observation.samples >= 2
                    and observation.errors == 0
                    and not self.snapshot.collection_error
                )
        self.snapshot.phase = phase
        self.snapshot.phases.append(PhaseResources(phase=phase, started_at=datetime.now(UTC)))
        self._phase_started = perf_counter()

    async def command(self, *args: str) -> str:
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            return await self.docker(*args)

    async def sample(self) -> RunResources:
        async with self._lock:
            await self._safe_sample()
            return self.snapshot.model_copy(deep=True)

    async def _safe_sample(self) -> None:
        self._update_phase_time()
        try:
            await self._sample()
            self.snapshot.collection_error = None
        except Exception:
            # Наблюдение не меняет результат тестов и не раскрывает ответ Docker.
            self.snapshot.collection_error = "Не удалось обновить метрики контейнеров"
            phase = "build" if self.snapshot.phase == "build" else "run"
            observation = self.snapshot.memory_observations.setdefault(phase, MemoryObservation())
            observation.errors += 1

    async def _container_ids(self) -> list[str]:
        listing = await self.command(
            "ps", "-aq", "--filter", f"label=tracker.test_run={self.run_id}"
        )
        builder = await self.command("ps", "-aq", "--filter", f"name=^/{self.builder_name}$")

        pooled = ""
        lease = lease_path(self.run_id)
        if lease.exists():
            state = read_json(lease)
            roles = state.get("roles", [])
            for role in roles:
                role = f"redis-{state['slot']}" if role == "redis" else role
                pooled += " " + await self.command(
                    "ps",
                    "-aq",
                    "--filter",
                    f"label={LABEL}={pool_name()}",
                    "--filter",
                    f"name=^{pool_name()}-{role}$",
                )
        return list(dict.fromkeys((listing + " " + builder + pooled).split()))[:MAX_CONTAINERS]

    async def _sample(self) -> None:
        identifiers = await self._container_ids()
        if not identifiers:
            initial_memory = await read_test_memory(self.command)
            self._merge_system_memory(initial_memory)
            for resource in self.snapshot.containers:
                self._mark_removed(resource)
            if self.snapshot.containers:
                self.snapshot.measured_at = datetime.now(UTC)
            return
        raw = await self.command("inspect", "--format", _INSPECT_FORMAT, *identifiers)
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        stats, stats_failed = await self._read_stats(rows)
        memory: list[TestContainerMemory] | None = None
        try:
            memory = await read_test_memory(self.command)
        except (RuntimeError, OSError, TimeoutError, ValueError, KeyError, TypeError):
            stats_failed = True
        self._merge_snapshot(rows, stats, memory)
        if memory is not None:
            self._merge_system_memory(memory)
        if stats_failed:
            raise RuntimeError("stats unavailable")

    async def _read_stats(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, str]], bool]:
        stats: dict[str, dict[str, str]] = {}
        running = [row["id"] for row in rows if row["state"].get("Running")]
        if running:
            try:
                output = await self.command(
                    "stats", "--no-stream", "--no-trunc", "--format", "{{json .}}", *running
                )
                stats = {
                    row["ID"]: row for line in output.splitlines() if (row := json.loads(line))
                }
            except (RuntimeError, OSError, TimeoutError, ValueError, KeyError, TypeError):
                return {}, True
        return stats, False

    def _merge_snapshot(
        self,
        rows: list[dict[str, Any]],
        stats: dict[str, dict[str, str]],
        memory: list[TestContainerMemory] | None = None,
    ) -> None:
        now = datetime.now(UTC)
        previous = {row.id: row for row in self.snapshot.containers}
        measured = {row.id: row.memory for row in memory or []}
        for row in rows:
            resource = self._container(row, stats.get(row["id"], {}), now)
            sample = measured.get(resource.id)
            if sample and row["state"].get("Running"):
                resource.memory_bytes = resource.memory_peak_bytes = sample.ram_bytes
                resource.swap_bytes = resource.swap_peak_bytes = sample.swap_bytes
                resource.combined_bytes = resource.combined_peak_bytes = sample.total_bytes
                resource.cpu_periods = sample.cpu_periods
                resource.cpu_throttled_periods = sample.cpu_throttled_periods
                resource.cpu_throttled_usec = sample.cpu_throttled_usec
            if resource.error:
                resource.error = self.redact(resource.error)[:MAX_LOG_CHARS]
            if resource.name == self.builder_name:
                resource.service = _BUILDER_SERVICE
            self._carry_evidence(resource, previous.get(resource.id))
            previous[resource.id] = resource
        present = {row["id"] for row in rows}
        for identifier, resource in previous.items():
            if identifier not in present:
                self._mark_removed(resource)
        self.snapshot.containers = list(previous.values())[-MAX_CONTAINERS:]
        self.snapshot.measured_at = now

    @staticmethod
    def _memory_totals(rows: list[TestContainerMemory], old: MemoryTotals | None) -> MemoryTotals:
        ram = sum(row.memory.ram_bytes for row in rows)
        swap = sum(row.memory.swap_bytes for row in rows)
        return MemoryTotals(
            ram_bytes=ram,
            swap_bytes=swap,
            combined_bytes=ram + swap,
            ram_peak_bytes=max(ram, old.ram_peak_bytes if old else 0),
            swap_peak_bytes=max(swap, old.swap_peak_bytes if old else 0),
            combined_peak_bytes=max(ram + swap, old.combined_peak_bytes if old else 0),
        )

    def _observe_memory(self, memory: list[TestContainerMemory]) -> None:
        phase = "build" if self.snapshot.phase == "build" else "run"
        own = [
            row
            for row in memory
            if (
                row.name == self.builder_name
                if phase == "build"
                else row.name == f"tracker-check-{self.run_id.hex}-run"
            )
        ]
        if not own:
            return
        previous = self.snapshot.memory_observations.get(phase)
        self.snapshot.memory_observations[phase] = MemoryObservation(
            **self._memory_totals(own, previous).model_dump(),
            samples=(previous.samples if previous else 0) + 1,
            errors=previous.errors if previous else 0,
            measured_at=datetime.now(UTC),
        )

    def _merge_system_memory(self, memory: list[TestContainerMemory]) -> None:
        self._observe_memory(memory)
        worker = next(
            (
                row
                for row in memory
                if row.kind == "worker" and row.id.startswith(socket.gethostname())
            ),
            None,
        )
        if worker is not None:
            evidence = self.snapshot.executor
            if evidence is None or evidence.container_id != worker.id:
                evidence = ExecutorResources(
                    container_id=worker.id, oom_kills_start=worker.memory.oom_kills
                )
                self.snapshot.executor = evidence
            evidence.observe(worker.memory.oom_kills)
        old = self.snapshot.system_memory
        totals = self._memory_totals(memory, old)
        components = {}
        for kind in ("application", "pool", "worker", "agent"):
            components[kind] = self._memory_totals(
                [row for row in memory if row.kind == kind],
                old.components.get(kind) if old else None,
            )
        tickets = read_json(root() / "tickets.json")
        ticket = tickets.get(str(self.run_id), {})
        self.snapshot.admission = {
            key: ticket[key]
            for key in ("memory", "stage", "estimates", "decision", "observed_samples")
            if key in ticket
        }
        available, swap = None, None
        try:
            from pathlib import Path

            values = {
                line.split(":", 1)[0]: int(line.split()[1]) * 1024
                for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith(("MemAvailable:", "SwapFree:"))
            }
            available, swap = values.get("MemAvailable"), values.get("SwapFree")
        except FileNotFoundError:
            pass  # Локальный macOS не предоставляет /proc.
        self.snapshot.system_memory = SystemMemoryResources(
            **totals.model_dump(),
            measured_at=datetime.now(UTC),
            budget_bytes=self.budget_bytes,
            budget_exceeded=self.budget_bytes is not None
            and totals.combined_bytes > self.budget_bytes,
            active_runs=len(tickets),
            parallel_limit=self.parallel_limit,
            estimated_runs_bytes=sum(
                max(int(ticket["memory"]), int(ticket.get("observed_peak", 0)))
                for ticket in tickets.values()
            ),
            host_available_ram_bytes=available,
            host_free_swap_bytes=swap,
            components=components,
        )

    @staticmethod
    def _carry_evidence(resource: ContainerResources, old: ContainerResources | None) -> None:
        for field in _PEAK_FIELDS:
            values = [
                v for v in (getattr(resource, field), getattr(old, field, None)) if v is not None
            ]
            setattr(resource, field, max(values) if values else None)
        if old:
            for field in ("cpu_periods", "cpu_throttled_periods", "cpu_throttled_usec"):
                if getattr(resource, field) is None:
                    setattr(resource, field, getattr(old, field))
            resource.logs = old.logs
            resource.oom_killed |= old.oom_killed

    @staticmethod
    def _mark_removed(resource: ContainerResources) -> None:
        resource.status = _REMOVED_STATUS
        resource.memory_bytes = None
        resource.swap_bytes = None
        resource.combined_bytes = None
        resource.cpu_percent = None
        resource.pids = None
        resource.health = None

    @staticmethod
    def _container(row: dict[str, Any], stats: dict[str, str], now: datetime) -> ContainerResources:
        state = row["state"]
        memory = _memory_bytes(stats.get("MemUsage", "").split("/")[0])
        cpu = _number(stats.get("CPUPerc", ""))
        quota = row.get("cpu_quota", 0)
        period = row.get("cpu_period", 0)
        cpu_limit = (
            None
            if quota == -1
            else row.get("nano_cpus", 0) / NANO_CPUS_PER_CORE
            or (quota / period if quota > 0 and period > 0 else None)
        )
        name = row["name"].lstrip("/")
        service = row.get("service") or "Подготовка"
        prefix = pool_name() + "-"
        if row.get("pool") == pool_name() and name.startswith(prefix):
            role = name.removeprefix(prefix)
            service = {"postgres": "PostgreSQL", "mysql": "MySQL"}.get(
                role, "Redis" if role.startswith("redis-") else "Общий сервис"
            )
        return ContainerResources(
            id=row["id"],
            name=name,
            service=service,
            measured_at=now,
            status=state.get("Status", "unknown"),
            memory_bytes=memory,
            memory_peak_bytes=memory,
            memory_limit_bytes=row.get("memory_limit") or None,
            cpu_percent=cpu,
            cpu_peak_percent=cpu,
            cpu_limit=cpu_limit,
            pids=int(stats["PIDs"]) if str(stats.get("PIDs", "")).isdigit() else None,
            pids_limit=row.get("pids_limit") if (row.get("pids_limit") or 0) > 0 else None,
            exit_code=state.get("ExitCode") if not state.get("Running") else None,
            oom_killed=state.get("OOMKilled") is True,
            health=state.get("Health", {}).get("Status"),
            error=state.get("Error") or None,
        )

    async def capture(self, *, failed: bool) -> RunResources:
        """
        Сохраняет диагностику перед удалением builder или всего окружения.
        """
        try:
            async with asyncio.timeout(DIAGNOSTICS_TIMEOUT_SECONDS):
                async with self._lock:
                    await self._safe_sample()
                    if failed:
                        await self._collect_logs()
        except TimeoutError:
            self.snapshot.collection_error = "Сбор диагностики не завершён: превышен таймаут"
        except Exception:
            self.snapshot.collection_error = "Не удалось завершить сбор диагностики"
        return self.snapshot.model_copy(deep=True)

    async def _collect_logs(self) -> None:
        for row in self.snapshot.containers:
            if row.logs is not None:
                continue
            try:
                row.logs = self.redact(
                    await self.command("logs", "--tail", str(MAX_LOG_LINES), row.id)
                )[-MAX_LOG_CHARS:]
            except Exception:
                row.logs = "Логи контейнера недоступны"

    async def finish(self, *, failed: bool) -> RunResources:
        self._update_phase_time(close=True)
        await self.capture(failed=failed)
        return self.final_snapshot()

    def final_snapshot(self, *, collection_error: str | None = None) -> RunResources:
        self._update_phase_time(close=True)
        if collection_error is not None:
            self.snapshot.collection_error = collection_error
        self.snapshot.finalized = True
        return self.snapshot.model_copy(deep=True)
