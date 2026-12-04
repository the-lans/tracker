"""
Межпроцессное совместное чтение и исключительное обновление общего кода чатов.
"""

from __future__ import annotations

import asyncio
import fcntl
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from services.chat_paths import project_root

_POLL_SECONDS = 0.05


@asynccontextmanager
async def repository_files_lock(
    repository_id: uuid.UUID, *, exclusive: bool, wait_seconds: float = 0
) -> AsyncIterator[bool]:
    """Блокировка общего тома без TTL; после завершения процесса освобождается ОС."""
    root = project_root() / "locks"
    root.mkdir(parents=True, exist_ok=True)
    with (root / f"{repository_id}.lock").open("a") as handle:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        deadline = asyncio.get_running_loop().time() + wait_seconds
        while True:
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                if asyncio.get_running_loop().time() >= deadline:
                    yield False
                    return
                await asyncio.sleep(_POLL_SECONDS)
            else:
                break
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
