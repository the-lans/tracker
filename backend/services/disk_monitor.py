"""Недорогие замеры файловых систем и допуск новых сборок."""

from __future__ import annotations

import errno
import os
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel

from services.claude_config import resolve_sessions_root
from services.task_workspace import resolve_repos_root

if TYPE_CHECKING:
    from db.models.settings import SystemSettings


class DiskLimits(Protocol):
    @property
    def disk_build_reserve_gib(self) -> int: ...

    @property
    def disk_critical_gib(self) -> int: ...


DiskLevel = Literal["normal", "warning", "critical", "emergency", "unknown"]
GIB = 1024**3
MIN_FREE_INODE_RATIO = 0.01
DEFAULT_CRITICAL_FREE_GIB = 5
DISK_SNAPSHOT_KEY = "monitoring:disk"
CLEANUP_RESULT_KEY = "monitoring:disk_cleanup"


class FilesystemSample(BaseModel):
    path: str
    device: int
    total_bytes: int
    free_bytes: int
    free_inodes: int
    total_inodes: int


class DiskSnapshot(BaseModel):
    measured_at: datetime
    level: DiskLevel
    filesystems: list[FilesystemSample]
    errors: list[str] = []
    growth_bytes_per_second: float | None = None
    critical_free_bytes: int = DEFAULT_CRITICAL_FREE_GIB * GIB


def sample_filesystems(paths: list[Path] | None = None) -> tuple[list[FilesystemSample], list[str]]:
    samples: list[FilesystemSample] = []
    errors: list[str] = []
    # / видит свободное место backing filesystem Docker; данные могут быть на других дисках.
    for path in paths or [Path("/"), resolve_repos_root(), resolve_sessions_root()]:
        try:
            stat = os.statvfs(path)
            device = path.stat().st_dev
            samples.append(
                FilesystemSample(
                    path=str(path),
                    device=device,
                    total_bytes=stat.f_blocks * stat.f_frsize,
                    free_bytes=stat.f_bavail * stat.f_frsize,
                    free_inodes=stat.f_favail,
                    total_inodes=stat.f_files,
                )
            )
        except OSError:
            errors.append(str(path))
    return samples, errors


def disk_level(samples: list[FilesystemSample], settings: SystemSettings) -> DiskLevel:
    if not samples:
        return "unknown"
    free = min(s.free_bytes for s in samples)
    if any(
        s.total_inodes and s.free_inodes / s.total_inodes < MIN_FREE_INODE_RATIO for s in samples
    ):
        return "critical"
    levels: tuple[DiskLevel, ...] = ("emergency", "critical", "warning")
    for name in levels:
        if free < getattr(settings, f"disk_{name}_gib") * GIB:
            return name
    return "normal"


def build_disk_reason(
    settings: DiskLimits, *, reservations: int = 0
) -> tuple[str | None, dict[str, Any]]:
    samples, errors = sample_filesystems()
    # Дополнительная сборка должна оставить резерв каждой уже допущенной сборке.
    required = (
        settings.disk_critical_gib + (reservations + 1) * settings.disk_build_reserve_gib
    ) * GIB
    details: dict[str, Any] = {
        "filesystems": [s.model_dump() for s in samples],
        "required_free_bytes": required,
        "errors": errors,
    }
    if errors or not samples:
        return "Ожидание доступного замера диска перед сборкой", details
    if any(
        s.free_bytes < required
        or (s.total_inodes and s.free_inodes / s.total_inodes < MIN_FREE_INODE_RATIO)
        for s in samples
    ):
        return "Ожидание свободного места или inode на диске перед сборкой", details
    return None, details


def disk_error_message(error: BaseException | str) -> str | None:
    text = str(error).lower()
    if (
        isinstance(error, OSError)
        and error.errno == errno.ENOSPC
        or "no space left on device" in text
    ):
        return (
            "Недостаточно места или inode на диске сервера. "
            "Администратору нужно освободить место; повтор операции пока не выполнен."
        )
    if "misconf" in text and "rdb" in text:
        return (
            "Redis заблокировал запись после ошибки сохранения на диск. "
            "Проверьте свободное место и журнал Redis; повтор операции пока не выполнен."
        )
    return None
