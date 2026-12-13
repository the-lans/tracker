"""Стартовые оценки памяти из существующей истории проверок, без лимитов Docker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
import yaml

from db.models.tasks import Task
from db.models.test_runs import TestRun
from db.session import async_session_factory
from services.task_workspace import task_repos_path
from services.test_build_cache import cache_state
from services.test_profile import detect_pool_adapter
from services.test_resources import MIB

HISTORY_LIMIT = 20
HISTORY_DAYS = 30
HISTORY_SCAN_LIMIT = 100
BUILD_START_MB = 512
RUN_START_MB = 256
WEIGHT = 0.3
MARGIN = 1.15


def estimate(
    peaks: list[int], floor: int, *, lower_bounds: list[int] | None = None
) -> dict[str, Any]:
    """Вход от старых к новым: среднее с весом свежих + защита последних пиков."""
    values = [value for value in peaks if value > 0][-HISTORY_LIMIT:]
    average = float(values[0]) if values else 0.0
    for value in values[1:]:
        average = WEIGHT * value + (1 - WEIGHT) * average
    bounds = [value for value in lower_bounds or [] if value > 0]
    memory = (
        math.ceil(max(average, max(values[-3:], default=0), max(bounds, default=0)) * MARGIN / MIB)
        * MIB
    )
    return {
        "memory": max(floor, memory),
        "source": "history" if values or bounds else "default",
        "samples": len(values) + len(bounds),
        "partial_samples": len(bounds),
    }


def environment_key(profile: dict[str, Any]) -> str:
    # Пул подменяет DSN/пароли в снимке прогона. Для истории используем исходное окружение.
    return str(
        profile.get("memory_history", {}).get("environment_key")
        or hashlib.sha256(
            json.dumps(profile.get("environment", {}), sort_keys=True).encode()
        ).hexdigest()
    )


def configuration_files(profile: dict[str, Any], source: Path) -> set[Path]:
    paths = {source / name for name in profile.get("compose_files", ["compose.yml"])}
    contexts = {source}
    for path in list(paths):
        if not path.resolve().is_relative_to(source.resolve()) or not path.is_file():
            continue
        try:
            config = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError:
            continue  # Ошибку Compose покажет штатная подготовка; хеш файла всё равно изменится.
        if not isinstance(config, dict) or not isinstance(config.get("services"), dict):
            continue
        for service in config["services"].values():
            if not isinstance(service, dict) or not service.get("build"):
                continue
            build = service["build"]
            if not isinstance(build, (str, dict)):
                continue
            context_name = build if isinstance(build, str) else build.get("context", ".")
            if not isinstance(context_name, str):
                continue
            context = source / context_name
            if context.resolve().is_relative_to(source.resolve()):
                contexts.add(context)
                dockerfile = (
                    build.get("dockerfile", "Dockerfile")
                    if isinstance(build, dict)
                    else "Dockerfile"
                )
                if isinstance(dockerfile, str):
                    paths.add(context / dockerfile)

    for context in contexts:
        for pattern in (
            "*Dockerfile*",
            "*.lock",
            "requirements*.txt",
            "pyproject.toml",
            ".dockerignore",
        ):
            paths.update(context.glob(pattern))
    return paths


def configuration_keys(profile: dict[str, Any], source: Path, check: str) -> dict[str, str]:
    """Хешируем конфигурацию, не код приложения; значения окружения не сохраняем."""
    files = {}
    try:
        if not source.is_dir():
            return {}
        for path in configuration_files(profile, source):
            path = path.resolve()
            if path.is_relative_to(source.resolve()) and path.is_file():
                with path.open("rb") as stream:
                    files[path.relative_to(source.resolve()).as_posix()] = hashlib.file_digest(
                        stream, "sha256"
                    ).hexdigest()
    except OSError:
        return {}  # Нет достоверной конфигурации — используем стартовый резерв, не чужую историю.
    build = {key: profile.get(key) for key in ("runner_image", "service", "compose_files")}
    build["files"] = files
    build["environment"] = environment_key(profile)
    # Изменения окружения могут менять набор тестов и расход памяти.
    runtime = {
        key: profile.get(key)
        for key in (
            "start_dependencies",
            "pool_adapter",
            "services",
            "working_directory",
        )
    }
    runtime.update(
        build=build,
        environment=environment_key(profile),
        check=check,
        command=profile.get("commands", {}).get(check),
    )
    return {
        phase: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        for phase, value in (("build", build), ("run", runtime))
    }


def history_estimate(
    rows: list[dict[str, Any]],
    keys: dict[str, str],
    phase: str,
    floor: int,
    cache: str | None = None,
) -> dict[str, Any]:
    complete, bounds = [], []
    count = 0
    # SQL возвращает свежие первыми. Ограничиваем суммарно полные и частичные наблюдения.
    for resources in rows:
        context = resources.get("memory_history", {})
        sample = resources.get("memory_observations", {}).get(phase, {})
        if phase == "build" and cache is not None and context.get("cache") != cache:
            continue
        if not keys.get(phase) or context.get("keys", {}).get(phase) != keys[phase]:
            continue
        peak = int(sample.get("combined_peak_bytes", 0))
        if peak <= 0 or sample.get("samples", 0) < 1:
            continue
        if sample.get("complete") and sample.get("samples", 0) >= 2 and not sample.get("oom"):
            complete.append(peak)
        else:
            bounds.append(peak)  # Пропуск замера/OOM не доказывают, что потребность была ниже.
            floor = max(floor, int(context.get("estimates", {}).get(phase, {}).get("memory", 0)))
        count += 1
        if count == HISTORY_LIMIT:
            break
    return estimate(list(reversed(complete)), floor, lower_bounds=bounds)


async def prepare(run: TestRun) -> dict[str, Any]:
    """Пересчёт перед допуском; настройки репозитория и секреты не изменяются."""
    async with async_session_factory() as db:
        task = await db.get(Task, run.task_id)
        if task is None:
            return {}
        source = Path(task_repos_path(task)) / run.repository_name
        if run.profile.get("shared_services", True) and run.profile.get("pool_adapter") is None:
            adapter = detect_pool_adapter(source)
            if adapter:
                run.profile = {**run.profile, "pool_adapter": adapter}
        keys = await asyncio.to_thread(configuration_keys, run.profile, source, run.check)
        rows = list(
            (
                await db.execute(
                    sa.select(
                        TestRun.resource_usage["memory_history"].label("memory_history"),
                        TestRun.resource_usage["memory_observations"].label("memory_observations"),
                    )
                    .where(
                        TestRun.repository_id == run.repository_id,
                        TestRun.finished_at >= datetime.now(UTC) - timedelta(days=HISTORY_DAYS),
                        TestRun.status.in_(("passed", "failed", "ci_error")),
                    )
                    .order_by(TestRun.finished_at.desc())
                    .limit(HISTORY_SCAN_LIMIT)
                )
            )
            .mappings()
            .all()
        )
    observations = [
        dict(row)
        for row in rows
        if isinstance(row["memory_history"], dict) and isinstance(row["memory_observations"], dict)
    ]
    floor = int(run.profile.get("memory_reservation_mb", RUN_START_MB)) * MIB
    cache = cache_state(run.repository_id)
    estimates = {
        "build": history_estimate(observations, keys, "build", BUILD_START_MB * MIB, cache),
        "run": history_estimate(observations, keys, "run", floor),
    }
    if estimates["run"]["source"] == "default" and "memory_reservation_mb" in run.profile:
        estimates["run"]["source"] = "profile"
    return {
        "keys": keys,
        "estimates": estimates,
        "cache": cache,
        "environment_key": environment_key(run.profile),
    }
