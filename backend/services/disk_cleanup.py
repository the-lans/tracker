"""
Адресная очистка; её блокировка не зависит от доступности Redis.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from httpx import HTTPError
from kombu.exceptions import OperationalError
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app_logging.config import get_logger
from db.session import async_session_factory
from services.container_monitor import run_docker
from services.disk_monitor import (
    CLEANUP_RESULT_KEY,
    DISK_SNAPSHOT_KEY,
    GIB,
    DiskSnapshot,
    FilesystemSample,
    disk_level,
    sample_filesystems,
)
from services.docker_image_cleanup import cleanup_docker_images
from services.notifications import NotificationEvent, notify_admins
from services.redis_connection import redis_connection
from services.session_file_cleanup import cleanup_session_files
from services.system_settings import get_system_settings
from services.task_workspace import resolve_repos_root
from services.test_build_cache import cleanup_build_cache

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.settings import SystemSettings

logger = get_logger("disk_cleanup")

STATE_DIRECTORY = ".disk-maintenance"
CLEANUP_STATE_FILE = "cleanup.json"
SNAPSHOT_STATE_FILE = "snapshot.json"
REQUEST_STATE_FILE = "requested.json"
STATE_TTL_SECONDS = 24 * 60 * 60
DOCKER_PRUNE_TIMEOUT_SECONDS = 120
CLEANUP_STEP_TIMEOUT_SECONDS = 180
ERROR_PREVIEW_CHARS = 300
CLEANUP_REQUEST_INTERVAL = timedelta(minutes=5)
SNAPSHOT_MAX_AGE = timedelta(minutes=15)


def state_root() -> Path:
    root = resolve_repos_root() / STATE_DIRECTORY
    root.mkdir(exist_ok=True, parents=True)
    return root


@contextmanager
def cleanup_lock(name: str = "cleanup") -> Iterator[bool]:
    with (state_root() / f"{name}.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_state(name: str) -> dict[str, Any]:
    try:
        value = json.loads((state_root() / name).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


async def store_state(redis: Redis, name: str, key: str, value: dict[str, Any]) -> None:
    # Локальный отчёт работает при MISCONF; поздний старый проход не затирает новый замер.
    with cleanup_lock("state") as owned:
        if not owned:
            return
        previous = read_state(name)
        if name == SNAPSHOT_STATE_FILE and previous.get("measured_at", "") > value.get(
            "measured_at", ""
        ):
            return
        path = state_root() / name
        temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.next")
        temporary.write_text(json.dumps(value))
        temporary.replace(path)
    try:
        await redis.set(key, json.dumps(value), ex=STATE_TTL_SECONDS)
    except RedisError:
        logger.warning("disk_state_redis_unavailable")


def cleanup_commands(settings: SystemSettings) -> list[tuple[str, ...]]:
    return [
        ("builder", "prune", "-f", "--keep-storage", f"{settings.disk_build_cache_max_gib}GB"),
        (
            "container",
            "prune",
            "-f",
            "--filter",
            f"until={settings.disk_stopped_container_hours}h",
            "--filter",
            "label=tracker.task",
            "--filter",
            "label!=com.docker.compose.project",
        ),
        (
            "container",
            "prune",
            "-f",
            "--filter",
            f"until={settings.disk_stopped_container_hours}h",
            "--filter",
            "label=tracker.task_code",
            "--filter",
            "label!=com.docker.compose.project",
        ),
    ]


async def _cleanup_docker(
    db: AsyncSession,
    *,
    commands: list[tuple[str, ...]],
    filesystems: list[FilesystemSample],
    warning_gib: int,
) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for command in commands:
        try:
            async with asyncio.timeout(DOCKER_PRUNE_TIMEOUT_SECONDS):
                await run_docker(*command, check=True)
            steps.append({"step": " ".join(command), "status": "success"})
        except (RuntimeError, OSError, TimeoutError) as exc:
            steps.append(
                {
                    "step": " ".join(command),
                    "status": "failed",
                    "error": str(exc)[:ERROR_PREVIEW_CHARS],
                }
            )
    for name, operation in [
        ("images", cleanup_docker_images),
        ("build_cache", cleanup_build_cache),
    ]:
        try:
            if name == "images" and any(s.free_bytes < warning_gib * GIB for s in filesystems):
                steps.append(
                    {
                        "step": name,
                        "status": "skipped",
                        "reason": (
                            "Подготовка защиты образов требует диска; "
                            "оставлены кэш и временные файлы"
                        ),
                    }
                )
                continue
            async with asyncio.timeout(CLEANUP_STEP_TIMEOUT_SECONDS):
                outcome = await operation(db)
            errors = getattr(outcome, "errors", {})
            steps.append(
                {
                    "step": name,
                    "status": "failed" if errors else "success",
                    "error": str(errors)[:ERROR_PREVIEW_CHARS] if errors else None,
                }
            )
        except (
            RuntimeError,
            OSError,
            TimeoutError,
            RedisError,
            SQLAlchemyError,
            HTTPError,
        ) as exc:
            await db.rollback()
            steps.append(
                {"step": name, "status": "failed", "error": str(exc)[:ERROR_PREVIEW_CHARS]}
            )
    return steps


async def cleanup_disk(
    db: AsyncSession, redis: Redis, *, force: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    settings = await get_system_settings(db)
    warning_gib = settings.disk_warning_gib
    with cleanup_lock() as owned:
        if not owned:
            return {"status": "busy"}
        previous = read_state(CLEANUP_STATE_FILE)
        if not force and not dry_run and previous.get("finished_at"):
            if datetime.now(UTC) - datetime.fromisoformat(previous["finished_at"]) < timedelta(
                hours=settings.disk_cleanup_interval_hours
            ):
                return previous
        before, _ = sample_filesystems()
        commands = cleanup_commands(settings)
        result: dict[str, Any] = {
            "started_at": datetime.now(UTC).isoformat(),
            "dry_run": dry_run,
            "steps": [],
            "commands": commands,
        }
        if not dry_run:
            result["steps"].extend(
                await _cleanup_docker(
                    db,
                    commands=commands,
                    filesystems=before,
                    warning_gib=warning_gib,
                )
            )
        try:
            settings = await get_system_settings(db)
            result["sessions"] = await cleanup_session_files(
                db, redis, settings=settings, dry_run=dry_run
            )
            if result["sessions"].get("failed"):
                result["steps"].append(
                    {
                        "step": "sessions",
                        "status": "failed",
                        "error": "Некоторые сессии не очищены; подробности в журнале ошибок",
                    }
                )
        except (RuntimeError, OSError, RedisError, SQLAlchemyError) as exc:
            await db.rollback()
            result["steps"].append(
                {"step": "sessions", "status": "failed", "error": str(exc)[:ERROR_PREVIEW_CHARS]}
            )
        after, errors = sample_filesystems()
        result.update(
            finished_at=datetime.now(UTC).isoformat(),
            filesystems=[s.model_dump() for s in after],
            freed_bytes=max(
                0,
                min((s.free_bytes for s in after), default=0)
                - min((s.free_bytes for s in before), default=0),
            ),
        )
        if errors:
            result["steps"].append(
                {
                    "step": "measurement",
                    "status": "failed",
                    "error": "Замер файловых систем недоступен",
                }
            )
        result["status"] = (
            "failed" if any(s["status"] == "failed" for s in result["steps"]) else "success"
        )
        if not dry_run:
            await store_state(redis, CLEANUP_STATE_FILE, CLEANUP_RESULT_KEY, result)
            logger.info(
                "disk_cleanup_finished", status=result["status"], freed_bytes=result["freed_bytes"]
            )
        return result


async def monitor_disk(db: AsyncSession, redis: Redis) -> DiskSnapshot:
    settings = await get_system_settings(db)
    raw = read_state(SNAPSHOT_STATE_FILE)
    try:
        previous = DiskSnapshot.model_validate(raw) if raw else None
    except ValidationError:
        previous = None
    samples, errors = sample_filesystems()
    level = disk_level(samples, settings) if not errors else "unknown"
    if previous and previous.level in ("critical", "emergency") and level in ("normal", "warning"):
        if min((s.free_bytes for s in samples), default=0) < settings.disk_recovery_gib * GIB:
            level = "critical"
    snapshot = DiskSnapshot(
        measured_at=datetime.now(UTC),
        level=level,
        filesystems=samples,
        errors=errors,
        critical_free_bytes=settings.disk_critical_gib * GIB,
    )
    if previous and samples and previous.filesystems:
        elapsed = (snapshot.measured_at - previous.measured_at).total_seconds()
        if elapsed > 0:
            snapshot.growth_bytes_per_second = (
                min(s.free_bytes for s in previous.filesystems) - min(s.free_bytes for s in samples)
            ) / elapsed
    # Сначала освобождаем место; Redis мог уже запретить запись.
    try:
        await cleanup_disk(db, redis, force=level in ("warning", "critical", "emergency"))
    except (RuntimeError, OSError, RedisError, SQLAlchemyError, HTTPError) as exc:
        await db.rollback()
        logger.exception("disk_monitor_cleanup_failed", error_type=type(exc).__name__)
    await store_state(
        redis, SNAPSHOT_STATE_FILE, DISK_SNAPSHOT_KEY, snapshot.model_dump(mode="json")
    )
    if (previous is None and level != "normal") or (previous and previous.level != level):
        await notify_admins(
            db,
            event=NotificationEvent.DISK_RECOVERED
            if level == "normal"
            else NotificationEvent.DISK_PRESSURE,
            detail=(
                f"Состояние диска: {level}. "
                f"Свободно {min((s.free_bytes for s in samples), default=0) / GIB:.1f} ГиБ. "
                "Подробности в мониторинге."
            ),
        )
    return snapshot


async def run_cleanup_job() -> None:
    """
    Одинаковый проход для локального фонового запуска API и Celery.
    """
    async with async_session_factory() as db, redis_connection() as redis:
        await cleanup_disk(db, redis, force=True)


async def request_cleanup_for_wait() -> None:
    """
    Одна внеочередная очистка на 5 минут, вне общей блокировки допуска.
    """
    # periodic → test_runs: импорт обработчика только после регистрации модулей.
    from tasks.periodic import cleanup_disk_space

    try:
        with cleanup_lock() as owned:
            if not owned:
                return
            last = read_state(REQUEST_STATE_FILE).get("at")
            now = datetime.now(UTC)
            if last and now - datetime.fromisoformat(last) < CLEANUP_REQUEST_INTERVAL:
                return
            (state_root() / REQUEST_STATE_FILE).write_text(json.dumps({"at": now.isoformat()}))
        await asyncio.to_thread(cleanup_disk_space.apply_async, retry=False)
    except (OSError, RedisError, OperationalError):
        logger.debug("disk_cleanup_enqueue_deferred")


def read_disk_snapshot() -> dict[str, Any] | None:
    raw = read_state(SNAPSHOT_STATE_FILE)
    if not raw:
        return None
    try:
        snapshot = DiskSnapshot.model_validate(raw)
    except ValidationError:
        return None
    if datetime.now(UTC) - snapshot.measured_at > SNAPSHOT_MAX_AGE:
        snapshot.level = "unknown"
        snapshot.errors.append("Монитор не обновлял замер больше 15 минут")
    return snapshot.model_dump(mode="json")
