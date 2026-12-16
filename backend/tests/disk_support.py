"""Подготовка устаревших файлов для проверок очистки."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from services import disk_monitor as disk


def age(path: Path) -> None:
    old = (datetime.now(UTC) - timedelta(days=5)).timestamp()
    for p in [*path.rglob("*"), path]:
        os.utime(p, (old, old), follow_symlinks=False)


def sample(gib: float, *, inode_ratio: float = 0.5) -> disk.FilesystemSample:
    return disk.FilesystemSample(
        path="/data",
        device=1,
        total_bytes=50 * disk.GIB,
        free_bytes=int(gib * disk.GIB),
        free_inodes=int(10000 * inode_ratio),
        total_inodes=10000,
    )
