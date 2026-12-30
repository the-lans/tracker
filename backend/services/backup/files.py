"""Общие операции с файлами копии: SHA-256 и размер каталога."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Awaitable
from pathlib import Path

from services.backup.selection import BackupSelection

READ_CHUNK_BYTES = 1024 * 1024


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def tree_size(
    root: Path, *, selection: BackupSelection | None = None, maximum: bool = False
) -> int:
    """
    Сумма размеров обычных файлов каталога; недоступное не считается.
    """
    total = 0
    for directory, directories, files in os.walk(root):
        if selection is not None:
            directories[:] = [
                name
                for name in directories
                if not selection.excludes_path(
                    (Path(directory) / name).relative_to(root).as_posix()
                )
            ]
        for name in files:
            path = Path(directory) / name
            if selection is not None and selection.excludes_path(path.relative_to(root).as_posix()):
                continue
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total = max(total, info.st_size) if maximum else total + info.st_size
    return total


async def with_disk_reserve[Result](
    operation: Awaitable[Result],
    directory: Path,
    reserve_bytes: int,
) -> Result:
    """Не отпускать файловые ресурсы до завершения/отмены операции."""

    async def monitor() -> None:
        while True:
            free = (await asyncio.to_thread(shutil.disk_usage, directory)).free
            if free < reserve_bytes:
                raise OSError(errno.ENOSPC, "Недостаточно места: достигнут резерв диска")
            await asyncio.sleep(1)

    worker = asyncio.ensure_future(operation)
    watcher = asyncio.create_task(monitor())
    try:
        done, _ = await asyncio.wait((worker, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            await watcher
        return await worker
    finally:
        watcher.cancel()
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, watcher, return_exceptions=True)
