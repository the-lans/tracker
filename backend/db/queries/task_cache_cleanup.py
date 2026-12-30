"""
Выборка кандидатов для очистки рабочих каталогов без бизнес-решений и коммитов.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.sql import Select

from db.models.enums import ParentSummaryStatus, TaskStatus
from db.models.tasks import Task, TaskParentSummary
from db.models.test_runs import TestRun


def select_pending_cache_cleanup(
    *,
    finished_statuses: Collection[TaskStatus],
    active_run_statuses: Collection[str],
    limit: int,
) -> Select[UUID, datetime | None]:
    active_children = (
        sa.select(Task.id).where(Task.status == TaskStatus.IN_PROGRESS).correlate(None)
    )
    pending_summary = (
        sa.select(TaskParentSummary.id)
        .where(
            TaskParentSummary.parent_task_id == Task.id,
            TaskParentSummary.status == ParentSummaryStatus.PENDING,
            TaskParentSummary.child_task_id.in_(active_children),
        )
        .correlate(Task)
        .exists()
    )
    return (
        sa.select(Task.id, Task.finished_at)
        .where(
            Task.status.in_(finished_statuses),
            Task.finished_at.is_not(None),
            Task.workspace_cache_cleaned_at.is_(None),
            Task.chat_active.is_(False),
            Task.occupies_slot.is_(False),
            ~pending_summary,
            ~sa.exists().where(
                TestRun.task_id == Task.id,
                sa.or_(TestRun.status.in_(active_run_statuses), TestRun.cleanup_status != "done"),
            ),
        )
        .order_by(
            Task.workspace_cache_cleanup_attempted_at.asc().nulls_first(), Task.finished_at, Task.id
        )
        .limit(limit)
    )
