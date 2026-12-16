"""
Место на диске для страницы «Мониторинг» (раздел 15.5, 16.2 ТЗ).

Обход каталогов задач долгий, поэтому размеры volume считает периодическая
задача `measure_volume_usage` (сервис `worker`, где смонтированы все
volume) и кладёт в Redis; запрос страницы читает готовый замер. Размер базы —
`pg_database_size`, свободное место — у файловой системы каталога
репозиториев задач.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

import httpx
import sqlalchemy as sa
from pydantic import BaseModel, Field, ValidationError
from redis.exceptions import RedisError

from app_logging.config import get_logger
from services.claude_config import resolve_sessions_root
from services.docker_image_inventory import DockerImages
from services.knowledge_storage import knowledge_root
from services.log_rotation import resolve_archive_root
from services.task_artifacts import resolve_user_files_root
from services.task_workspace import resolve_repos_root

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("volume_usage")

VOLUME_USAGE_KEY = "monitoring:volume_usage"
# Замер раз в час; старше двух часов — задача не работает, показывать нечего.
VOLUME_USAGE_TTL = timedelta(hours=2)
DOCKER_STORAGE_TIMEOUT_SECONDS = 60


class Volume(StrEnum):
    TASK_REPOS = "task_repos"
    USER_FILES = "user_files"
    CLAUDE_SESSIONS = "claude_sessions"
    LOG_ARCHIVE = "log_archive"
    KNOWLEDGE = "knowledge"


VOLUME_ROOTS: dict[Volume, Callable[[], Path]] = {
    Volume.TASK_REPOS: resolve_repos_root,
    Volume.USER_FILES: resolve_user_files_root,
    Volume.CLAUDE_SESSIONS: resolve_sessions_root,
    Volume.LOG_ARCHIVE: resolve_archive_root,
    Volume.KNOWLEDGE: knowledge_root,
}


class DockerVolumeUsage(BaseModel):
    name: str
    size_bytes: int | None = Field(default=None, ge=0)


class DockerStorage(BaseModel):
    volumes: list[DockerVolumeUsage] = Field(default_factory=list)
    volumes_bytes: int | None = Field(default=None, ge=0)
    containers_writable_bytes: int | None = Field(default=None, ge=0)
    image_layers_bytes: int | None = None
    build_cache_bytes: int = 0
    unused_unshared_cache_bytes: int = 0


class VolumeSnapshot(BaseModel):
    docker: DockerStorage | None = None
    measured_at: datetime
    # None — каталога нет в контейнере, где шёл замер.
    sizes: dict[Volume, int | None]


@dataclass(frozen=True, slots=True)
class DiskUsage:
    volumes: VolumeSnapshot | None
    database_bytes: int
    free_bytes: int | None
    total_bytes: int | None


def directory_size(root: Path) -> int | None:
    """Сумма размеров файлов без перехода по симлинкам; недоступное пропускается."""
    if not root.is_dir():
        return None
    total = 0
    pending = [str(root)]
    while pending:
        try:
            entries = list(os.scandir(pending.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _measure() -> dict[Volume, int | None]:
    return {volume: directory_size(root()) for volume, root in VOLUME_ROOTS.items()}


async def store_volume_usage(redis_client: Redis, *, now: datetime) -> VolumeSnapshot:
    snapshot = VolumeSnapshot(
        measured_at=now, sizes=await asyncio.to_thread(_measure), docker=await read_docker_storage()
    )
    await redis_client.set(
        VOLUME_USAGE_KEY,
        snapshot.model_dump_json(),
        ex=int(VOLUME_USAGE_TTL.total_seconds()),
    )
    return snapshot


async def read_volume_usage(redis_client: Redis) -> VolumeSnapshot | None:
    try:
        raw = await redis_client.get(VOLUME_USAGE_KEY)
    except RedisError:
        logger.warning("volume_usage_unavailable")
        return None
    if raw is None:
        return None
    try:
        return VolumeSnapshot.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        logger.warning("volume_usage_invalid")
        return None


def _filesystem_usage(path: Path) -> tuple[int, int] | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.free, usage.total


async def disk_usage(db_session: AsyncSession, redis_client: Redis) -> DiskUsage:
    database_bytes = await db_session.scalar(
        sa.select(sa.func.pg_database_size(sa.func.current_database())),
    )
    filesystem = _filesystem_usage(resolve_repos_root())
    return DiskUsage(
        volumes=await read_volume_usage(redis_client),
        database_bytes=int(database_bytes or 0),
        free_bytes=filesystem[0] if filesystem else None,
        total_bytes=filesystem[1] if filesystem else None,
    )


def _known_size(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _complete_total(sizes: list[int | None]) -> int | None:
    return None if any(size is None for size in sizes) else sum(size or 0 for size in sizes)


def docker_storage_summary(data: dict[str, object]) -> DockerStorage:
    rows = data.get("BuildCache")
    cache = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    layers = data.get("LayersSize")
    raw_volumes = data.get("Volumes")
    volumes = []
    if isinstance(raw_volumes, list):
        for row in raw_volumes:
            if not isinstance(row, dict) or not isinstance(row.get("Name"), str):
                continue
            usage = row.get("UsageData")
            volumes.append(
                DockerVolumeUsage(
                    name=row["Name"],
                    size_bytes=_known_size(usage.get("Size")) if isinstance(usage, dict) else None,
                )
            )
    volumes.sort(key=lambda volume: (-(volume.size_bytes or 0), volume.name))
    containers = data.get("Containers")
    container_sizes = (
        [_known_size(row.get("SizeRw")) if isinstance(row, dict) else None for row in containers]
        if isinstance(containers, list)
        else None
    )
    return DockerStorage(
        volumes=volumes,
        volumes_bytes=_complete_total([volume.size_bytes for volume in volumes])
        if isinstance(raw_volumes, list) and len(volumes) == len(raw_volumes)
        else None,
        containers_writable_bytes=_complete_total(container_sizes)
        if container_sizes is not None
        else None,
        image_layers_bytes=layers if isinstance(layers, int) else None,
        build_cache_bytes=sum(int(row.get("Size", 0)) for row in cache),
        unused_unshared_cache_bytes=sum(
            int(row.get("Size", 0))
            for row in cache
            if row.get("InUse") is False and row.get("Shared") is False
        ),
    )


async def read_docker_storage() -> DockerStorage | None:
    try:
        async with asyncio.timeout(DOCKER_STORAGE_TIMEOUT_SECONDS), DockerImages() as docker:
            data = await docker.get("/system/df")
        return docker_storage_summary(data)
    except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError):
        logger.warning("docker_storage_measurement_unavailable")
        return None
