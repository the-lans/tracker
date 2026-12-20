"""Общие операции с файлами копии: SHA-256 и размер каталога."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from services.backup.selection import BackupSelection

READ_CHUNK_BYTES = 1024 * 1024


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def tree_size(root: Path, *, selection: BackupSelection | None = None) -> int:
    """Сумма размеров обычных файлов каталога; недоступное не считается."""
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
                total += info.st_size
    return total
