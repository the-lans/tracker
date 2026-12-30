"""
Адресная уборка воспроизводимых каталогов; исходники и неизвестное сохраняются.
"""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TypedDict

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from db.models.test_runs import TestRun
from db.queries.parent_summaries import summary_in_progress
from db.queries.task_cache_cleanup import select_pending_cache_cleanup
from services.backup.selection import (
    DEPENDENCY_DIRECTORIES,
    PROJECT_CACHES,
    BackupSelection,
    declared_cache,
)
from services.task_status import FINISHED_STATUSES, lock_task
from services.task_workspace import task_root
from services.test_run_results import ACTIVE_RUN_STATUSES

MAX_SCAN_SECONDS = 20
MAX_SCAN_ENTRIES = 100_000
CLEANUP_BATCH_SIZE = 20


class CacheCleanupResult(TypedDict, total=False):
    removed: list[str]
    complete: bool
    skipped: bool
    cursor: str | None


def pending_cache_cleanup() -> Select[uuid.UUID, datetime | None]:
    return select_pending_cache_cleanup(
        finished_statuses=FINISHED_STATUSES,
        active_run_statuses=ACTIVE_RUN_STATUSES,
        limit=CLEANUP_BATCH_SIZE,
    )


def clean_rebuildable(root: Path, *, after: str | None = None) -> CacheCleanupResult:
    if not root.is_dir() or root.is_symlink():
        return {"removed": [], "complete": True}
    selection = BackupSelection(root=root, component="task_repos")
    removed: list[str] = []
    pending = [root]
    # Лексикографический DFS позволяет продолжить обход после перезапуска worker.
    resume = Path(after).parts if after else ()
    cursor = after
    visited = 0
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    while pending:
        path = pending.pop()
        parts = path.relative_to(root).parts
        if parts and parts <= resume and resume[: len(parts)] != parts:
            continue
        if parts:
            if parts > resume:
                if visited >= MAX_SCAN_ENTRIES or (visited and time.monotonic() > deadline):
                    return {"removed": removed, "complete": False, "cursor": cursor}
                visited += 1
                cursor = path.relative_to(root).as_posix()
            if path.is_symlink() or not path.is_dir() or path.name == ".git":
                continue
            relative = path.relative_to(root).as_posix()
            if path.name in DEPENDENCY_DIRECTORIES | PROJECT_CACHES:
                if selection.excludes_path(relative):
                    # Git-ignore недостаточно для безвозвратного удаления зависимостей:
                    # пользователь мог править установленные пакеты. Нужна явная метка кеша.
                    if not declared_cache(path):
                        continue
                    shutil.rmtree(path)
                    removed.append(relative)
                    continue
        pending.extend(sorted(path.iterdir(), key=lambda entry: entry.name, reverse=True))
    return {"removed": removed, "complete": True, "cursor": None}


async def cleanup_finished_task_cache(
    db: AsyncSession, *, task_id: uuid.UUID, finished_at: datetime, repos_root: Path
) -> CacheCleanupResult:
    task = await lock_task(db, task_id)
    if (
        task is None
        or task.status not in FINISHED_STATUSES
        or task.finished_at != finished_at
        or task.chat_active
        or task.occupies_slot
        or task.workspace_cache_cleaned_at is not None
    ):
        await db.commit()
        return {"skipped": True}
    active = await db.scalar(
        sa.select(TestRun.id)
        .where(
            TestRun.task_id == task_id,
            sa.or_(TestRun.status.in_(ACTIVE_RUN_STATUSES), TestRun.cleanup_status != "done"),
        )
        .limit(1)
    )
    if active is not None or await summary_in_progress(db, task_id):
        await db.commit()
        return {"skipped": True}
    worker = asyncio.create_task(
        asyncio.to_thread(
            clean_rebuildable,
            task_root(repos_root, task),
            after=task.workspace_cache_cleanup_cursor,
        )
    )
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise
    except Exception:
        # Любой сбой обхода уступает очередь другим задачам, сохраняя прежний курсор.
        task.workspace_cache_cleanup_attempted_at = datetime.now(finished_at.tzinfo)
        await db.commit()
        raise
    task.workspace_cache_cleanup_attempted_at = datetime.now(finished_at.tzinfo)
    task.workspace_cache_cleanup_cursor = result.get("cursor")
    if result["complete"]:
        task.workspace_cache_cleaned_at = datetime.now(finished_at.tzinfo)
    await db.commit()
    return result
