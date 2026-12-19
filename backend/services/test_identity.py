"""
Стабильная идентичность проверки; ключ запроса не является идентичностью кода.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

SNAPSHOT_CHUNK_BYTES = 1024 * 1024
FILE_PERMISSION_MASK = 0o777


def check_identity(*parts: Any) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def snapshot_identity(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        record: tuple[str, ...]
        if path.is_symlink():
            record = (name, "link", str(path.readlink()))
        elif path.is_file():
            stat = path.stat()
            record = (name, "file", str(stat.st_mode & FILE_PERMISSION_MASK), str(stat.st_size))
        else:
            record = (name, "directory")
        digest.update(json.dumps(record, ensure_ascii=False).encode())
        digest.update(b"\0")
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as stream:
                while chunk := stream.read(SNAPSHOT_CHUNK_BYTES):
                    digest.update(chunk)
    return digest.hexdigest()
