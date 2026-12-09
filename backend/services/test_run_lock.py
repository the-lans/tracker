"""Владение исполнителем проверки на общем томе, без истекающего TTL."""

from __future__ import annotations

import fcntl
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TextIO

from services.task_workspace import resolve_repos_root


@dataclass
class _HeldLock:
    handle: TextIO
    users: int = 1
    accepting: bool = True

    def release(self) -> None:
        self.users -= 1
        if self.users == 0:
            fcntl.flock(self.handle, fcntl.LOCK_UN)
            self.handle.close()


LOCK_DIRECTORY = ".test-run-locks"


_owned: ContextVar[dict[uuid.UUID, _HeldLock]] = ContextVar("test_run_locks", default={})


@contextmanager
def execution_lock(run_id: uuid.UUID) -> Iterator[bool]:
    """Вложенные MCP/очистка принадлежат тому же дереву исполнения CI-агента."""
    owned = _owned.get()
    inherited = owned.get(run_id)
    if inherited is not None and inherited.accepting:
        inherited.users += 1
        try:
            yield True
        finally:
            inherited.release()
        return
    root = resolve_repos_root() / LOCK_DIRECTORY
    root.mkdir(parents=True, exist_ok=True)
    # Файл живёт вне очищаемого каталога прогона: inode нельзя менять под владельцем.
    handle = (root / f"{run_id}.lock").open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        yield False
        return
    except BaseException:
        handle.close()
        raise
    held = _HeldLock(handle)
    token = _owned.set({**owned, run_id: held})
    try:
        yield True
    finally:
        # Вложенный SDK-вызов мог пережить родительскую корутину. До его выхода
        # физическая блокировка сохраняется, а новые вложенные вызовы не допускаются.
        held.accepting = False
        _owned.reset(token)
        held.release()
