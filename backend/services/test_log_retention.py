"""
Почасовая очистка логов проверок по сроку от завершения задачи, без удаления итогов.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import sqlalchemy as sa

from db.models.enums import TaskStatus
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services.ci_log_files import remove_log
from services.test_run_results import ACTIVE_RUN_STATUSES

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

CLEANUP_BATCH_SIZE = 100


def expired_task_conditions(cutoff: datetime) -> tuple[sa.ColumnElement[bool], ...]:
    return (
        Task.status.in_((TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.ARCHIVED)),
        Task.finished_at < cutoff,
        Task.chat_active.is_(False),
        Task.occupies_slot.is_(False),
        ~sa.select(TestRun.id)
        .where(
            TestRun.task_id == Task.id,
            sa.or_(TestRun.status.in_(ACTIVE_RUN_STATUSES), TestRun.cleanup_status != "done"),
        )
        .correlate(Task)
        .exists(),
    )


def _remove_logs(task_code: str, run_id: uuid.UUID, attempts: int) -> None:
    for number in range(1, attempts + 2):
        try:
            remove_log(task_code, run_id, attempt=number)
        except FileNotFoundError:
            # Артефакты уже могли удалить по общему сроку хранения.
            pass


async def purge_old_test_logs(db_session: AsyncSession, *, now: datetime, hours: int) -> int:
    if hours == 0:
        return 0
    cutoff = now - timedelta(hours=hours)
    conditions = expired_task_conditions(cutoff)
    run_conditions = (
        TestRun.logs_cleaned_at.is_(None),
        TestRun.finished_at < cutoff,
        TestRun.cleanup_status == "done",
        TestRun.status.in_(
            ("passed", "failed", "cancelled", "timed_out", "ci_error", "check_error")
        ),
    )
    candidates = (
        await db_session.execute(
            sa.select(TestRun.id, TestRun.task_id)
            .join(Task, Task.id == TestRun.task_id)
            .where(*conditions, *run_conditions)
            .order_by(Task.finished_at, TestRun.id)
            .limit(CLEANUP_BATCH_SIZE)
        )
    ).all()
    cleaned = 0
    for run_id, task_id in candidates:
        # Порядок блокировок совпадает с запуском/перезапуском: задача → проверка.
        task = await db_session.scalar(
            sa.select(Task)
            .where(Task.id == task_id, *conditions)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if task is None:
            await db_session.commit()
            continue
        run = await db_session.scalar(
            sa.select(TestRun)
            .where(TestRun.id == run_id, *run_conditions)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run is not None:
            await asyncio.to_thread(_remove_logs, task.code, run.id, len(run.attempts or []))
            run.logs = ""
            run.log_artifact = None
            run.attempts = [dict(attempt, log_artifact=None) for attempt in (run.attempts or [])]
            run.logs_cleaned_at = now
            cleaned += 1
        await db_session.commit()
    return cleaned
