"""
Ограниченные снимки ресурсов и диагностика контейнеров одного прогона.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from services.test_service_pool import LABEL, lease_path, pool_name, read_json

DockerCommand = Callable[..., Awaitable[str]]
SAMPLE_INTERVAL_SECONDS = 5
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
_PEAK_FIELDS = ("memory_peak_bytes", "cpu_peak_percent")
_INSPECT_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},'
    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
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
    cpu_percent: float | None = None
    cpu_peak_percent: float | None = None
    cpu_limit: float | None = None
    pids: int | None = None
    pids_limit: int | None = None
    exit_code: int | None = None
    oom_killed: bool = False
    health: str | None = None
    error: str | None = None
    logs: str | None = None


class RunResources(BaseModel):
    wait_reason: str | None = None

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


class TestRunMonitor:
    __test__ = False

    def __init__(
        self, run_id: uuid.UUID, docker: DockerCommand, redact: Callable[[str], str]
    ) -> None:
        self.run_id = run_id
        self.docker = docker
        self.redact = redact
        self.snapshot = RunResources()
        self._lock = asyncio.Lock()
        self.builder_name = f"{_BUILDER_CONTAINER_PREFIX}{run_id.hex}"

    async def command(self, *args: str) -> str:
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            return await self.docker(*args)

    async def sample(self) -> RunResources:
        async with self._lock:
            await self._safe_sample()
            return self.snapshot.model_copy(deep=True)

    async def _safe_sample(self) -> None:
        try:
            await self._sample()
            self.snapshot.collection_error = None
        except Exception:
            # Наблюдение не меняет результат тестов и не раскрывает ответ Docker.
            self.snapshot.collection_error = "Не удалось обновить метрики контейнеров"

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
            for resource in self.snapshot.containers:
                self._mark_removed(resource)
            if self.snapshot.containers:
                self.snapshot.measured_at = datetime.now(UTC)
            return
        raw = await self.command("inspect", "--format", _INSPECT_FORMAT, *identifiers)
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        stats, stats_failed = await self._read_stats(rows)
        self._merge_snapshot(rows, stats)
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
    ) -> None:
        now = datetime.now(UTC)
        previous = {row.id: row for row in self.snapshot.containers}
        for row in rows:
            resource = self._container(row, stats.get(row["id"], {}), now)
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
    def _carry_evidence(resource: ContainerResources, old: ContainerResources | None) -> None:
        for field in _PEAK_FIELDS:
            values = [
                v for v in (getattr(resource, field), getattr(old, field, None)) if v is not None
            ]
            setattr(resource, field, max(values) if values else None)
        if old:
            resource.logs = old.logs
            resource.oom_killed |= old.oom_killed

    @staticmethod
    def _mark_removed(resource: ContainerResources) -> None:
        resource.status = _REMOVED_STATUS
        resource.memory_bytes = None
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
        cpu_limit = row.get("nano_cpus", 0) / NANO_CPUS_PER_CORE or (
            quota / period if quota > 0 and period > 0 else None
        )
        return ContainerResources(
            id=row["id"],
            name=row["name"].lstrip("/"),
            service=row.get("service") or "Подготовка",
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
        result = await self.capture(failed=failed)
        self.snapshot.finalized = True
        result.finalized = True
        return result
