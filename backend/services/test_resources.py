"""Обязательный бюджет одноразового Compose-прогона на общем сервере."""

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
DEFAULT_MEMORY_MB = 1024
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
CPU_PERIOD = 100_000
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


def _cpu_limit(service: dict[str, Any], limits: dict[str, Any], cap: float) -> float:
    try:
        quota = float(service.get("cpu_quota") or 0)
        period = float(service.get("cpu_period") or CPU_PERIOD)
        if period <= 0:
            raise ValueError
        quota_cpus = quota / period if quota > 0 else None
    except (ValueError, TypeError) as exc:
        raise ValidationError("Некорректная квота CPU в тестовом Compose") from exc
    return _positive_min(cap, service.get("cpus"), limits.get("cpus"), quota_cpus)


def limit_test_services(services: dict[str, Any], budget: TestResourceBudget) -> None:
    """
    Сумма лимитов всех сервисов укладывается в бюджет; меньшие лимиты сохраняются.
    """
    count = len(services)
    if not count:
        return
    memory_cap, cpu_cap = budget.memory // count, budget.cpus / count
    if memory_cap < MIN_SERVICE_MEMORY or cpu_cap < MIN_CPUS:
        raise ValidationError("Слишком много сервисов для бюджета тестового прогона")
    for service in services.values():
        resources = service.setdefault("deploy", {}).setdefault("resources", {})
        limits = resources.setdefault("limits", {})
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
        cpus = _cpu_limit(service, limits, cpu_cap)
        pids = int(_positive_min(budget.pids, service.get("pids_limit"), limits.get("pids")))
        # Приводим к одной форме: Compose требует совпадения deploy и полей сервиса.
        for key in _CPU_ALIASES:
            service.pop(key, None)
        service.update(mem_limit=memory, memswap_limit=memory, cpus=cpus, pids_limit=pids, scale=1)
        limits.update(memory=str(memory), cpus=str(cpus), pids=pids)
        if "mem_reservation" in service:
            service["mem_reservation"] = min(memory, memory_bytes(service["mem_reservation"]))
        reservations = resources.get("reservations", {})
        if "memory" in reservations:
            reservations["memory"] = str(min(memory, memory_bytes(reservations["memory"])))
        if "cpus" in reservations:
            reservations["cpus"] = str(_positive_min(cpus, reservations["cpus"]))
