"""
Политика памяти зависимостей, PID и относительного CPU-приоритета тестов.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from typing import Any

from services.errors import ValidationError

MIB = 1024 * 1024
MIN_SERVICE_MEMORY = 64 * MIB
MEMORY_BUDGET_ENV = "TRACKER_TEST_MEMORY_MB"
CPU_BUDGET_ENV = "TRACKER_TEST_CPUS"
PIDS_LIMIT_ENV = "TRACKER_TEST_PIDS_LIMIT"
DEFAULT_MEMORY_MB = 2048
DEFAULT_CPUS = 1.0
DEFAULT_PIDS_LIMIT = 128
MIN_CPUS = 0.01
_MEMORY_UNIT_POWERS = {"": 0, "b": 0, "k": 1, "m": 2, "g": 3}
_CPU_ALIASES = (
    "cpu_count",
    "cpu_percent",
    "cpu_period",
    "cpu_quota",
    "cpu_rt_runtime",
    "cpu_rt_period",
)
DEPENDENCY_MEMORY_MB = {"mysql": 512, "mariadb": 512, "postgres": 256, "redis": 64}
DEFAULT_DEPENDENCY_MEMORY_MB = 256
_MEMORY = re.compile(r"(\d+(?:\.\d+)?)\s*([bkmg]?(?:i?b)?)", re.I)


@dataclass(frozen=True, slots=True)
class TestResourceBudget:
    memory: int
    cpus: float
    pids: int

    @classmethod
    def from_environment(cls) -> TestResourceBudget:
        try:
            memory = int(os.environ.get(MEMORY_BUDGET_ENV, str(DEFAULT_MEMORY_MB))) * MIB
            cpus = float(os.environ.get(CPU_BUDGET_ENV, str(DEFAULT_CPUS)))
            pids = int(os.environ.get(PIDS_LIMIT_ENV, str(DEFAULT_PIDS_LIMIT)))
            if (
                memory < MIN_SERVICE_MEMORY
                or not math.isfinite(cpus)
                or cpus < MIN_CPUS
                or pids < 1
            ):
                raise ValueError
        except ValueError as exc:
            raise ValidationError("Некорректный бюджет ресурсов тестовых прогонов") from exc
        return cls(memory=memory, cpus=cpus, pids=pids)


def memory_bytes(value: Any) -> int:
    match = _MEMORY.fullmatch(str(value).strip())
    if match is None:
        raise ValidationError("Некорректный лимит памяти в тестовом Compose")
    unit = match[2].lower()
    power = _MEMORY_UNIT_POWERS[unit[:1]]
    return int(float(match[1]) * 1024**power)


def _positive_min(cap: float, *values: Any) -> float:
    try:
        for value in values:
            if value is not None:
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError
                if number > 0:
                    cap = min(cap, number)
    except (ValueError, TypeError) as exc:
        raise ValidationError("Некорректный лимит ресурсов в тестовом Compose") from exc
    return cap


def remove_cpu_limits(service: dict[str, Any]) -> None:
    """Свободный CPU распределяет Linux; shares задают только относительный приоритет."""
    for key in (*_CPU_ALIASES, "cpus", "cpuset"):
        service.pop(key, None)
    resources = service.get("deploy", {}).get("resources", {})
    for section in ("limits", "reservations"):
        resources.get(section, {}).pop("cpus", None)
    service["cpu_shares"] = 1024


def _service_role(service: dict[str, Any]) -> str:
    return str(service.get("image", "")).rsplit("/", 1)[-1].split(":")[0].split("@")[0]


def _memory_caps(
    services: dict[str, Any], budget: TestResourceBudget, main_service: str | None
) -> dict[str, int]:
    if main_service is None:
        return {name: budget.memory // len(services) for name in services}
    if main_service not in services:
        raise ValidationError("Сервис выполнения отсутствует в окружении")
    caps: dict[str, int] = {}
    for name, service in services.items():
        if name == main_service:
            continue
        configured = service.get("deploy", {}).get("resources", {}).get("limits", {})
        cap = DEPENDENCY_MEMORY_MB.get(_service_role(service), DEFAULT_DEPENDENCY_MEMORY_MB) * MIB
        caps[name] = int(
            _positive_min(
                cap,
                *(
                    memory_bytes(value)
                    for value in (
                        service.get("memswap_limit")
                        if service.get("memswap_limit", 0) not in (0, -1, None)
                        else service.get("mem_limit"),
                        configured.get("memory")
                        if service.get("memswap_limit", 0) in (0, -1, None)
                        else None,
                    )
                    if value is not None
                ),
            )
        )
    caps[main_service] = budget.memory
    return caps


def limit_test_services(
    services: dict[str, Any], budget: TestResourceBudget, *, main_service: str | None = None
) -> None:
    """
    CPU без квот; PID ограничен, память приложения свободна.
    """
    count = len(services)
    if not count:
        return
    memory_caps = _memory_caps(services, budget, main_service)
    if main_service is None and budget.memory // count < MIN_SERVICE_MEMORY:
        raise ValidationError("Слишком много сервисов для бюджета тестового прогона")
    for name, service in services.items():
        memory_cap = memory_caps[name]
        _set_service_limits(service, budget=budget, memory_cap=memory_cap)
        if name == main_service:
            remove_memory_limits(service)


def _set_service_limits(
    service: dict[str, Any],
    *,
    budget: TestResourceBudget,
    memory_cap: int,
) -> None:
    resources = service.setdefault("deploy", {}).setdefault("resources", {})
    limits = resources.setdefault("limits", {})
    combined = service.get("memswap_limit")
    if combined not in (None, 0, -1):
        memory_cap = min(memory_cap, memory_bytes(combined))
    memory = int(
        _positive_min(
            memory_cap,
            *(
                memory_bytes(value)
                for value in (service.get("mem_limit"), limits.get("memory"))
                if value is not None
            ),
        )
    )
    pids = int(_positive_min(budget.pids, service.get("pids_limit"), limits.get("pids")))
    # Приводим к одной форме: Compose требует совпадения deploy и полей сервиса.
    remove_cpu_limits(service)
    total_memory = memory_cap
    service.update(mem_limit=memory, memswap_limit=total_memory, pids_limit=pids, scale=1)
    limits.update(memory=str(memory), pids=pids)
    if "mem_reservation" in service:
        service["mem_reservation"] = min(memory, memory_bytes(service["mem_reservation"]))
    reservations = resources.get("reservations", {})
    if "memory" in reservations:
        reservations["memory"] = str(min(memory, memory_bytes(reservations["memory"])))


def remove_memory_limits(service: dict[str, Any]) -> None:
    """Тестовому приложению память распределяет Linux; исходный Compose не меняется."""
    for key in ("mem_limit", "memswap_limit", "mem_reservation", "mem_swappiness"):
        service.pop(key, None)
    resources = service.get("deploy", {}).get("resources", {})
    for section in ("limits", "reservations"):
        resources.get(section, {}).pop("memory", None)
