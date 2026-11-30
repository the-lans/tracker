"""
Явный пропуск упавшей ноды и переход в паузу без нового прогона.
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.enums import NodeLogStatus, NodeLogTriggerType, TaskStatus
from db.models.logs import NodeLog
from db.models.pipelines import TaskNode
from db.models.tasks import Task
from services.task_status import lock_task, transition_task_status

logger = get_logger("failure_continuation")


async def pause_after_failure(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    expected_failure_at: str | None,
) -> Task | None:
    task = await lock_task(db_session, task_id)
    if task is None or task.status is not TaskStatus.FAILED:
        return None
    failure_at = task.finished_at.isoformat() if task.finished_at is not None else None
    if failure_at != expected_failure_at:
        logger.info("failure_continuation_stale", task_id=str(task_id))
        return None
    # Ошибка подготовки до выполнения первой ноды не должна пропускать её.
    failed_attempt = sa.select(NodeLog.id).where(
        NodeLog.task_id == task_id,
        NodeLog.node_id == TaskNode.node_id,
        NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
        NodeLog.status == NodeLogStatus.FAILED,
    )
    if task.reset_at is not None:
        failed_attempt = failed_attempt.where(NodeLog.started_at >= task.reset_at)
    skipped = await db_session.execute(
        sa.update(TaskNode)
        .where(
            TaskNode.task_id == task_id,
            TaskNode.order_index == task.last_failed_order_index,
            TaskNode.is_enabled == sa.true(),
            failed_attempt.exists(),
        )
        .values(is_enabled=False)
        .returning(TaskNode.node_id),
    )
    skipped_node_id = skipped.scalar_one_or_none()
    task = await transition_task_status(
        db_session=db_session,
        task_id=task_id,
        from_status=TaskStatus.FAILED,
        to_status=TaskStatus.PAUSED,
        extra_values={"manual_requests_closed": False},
    )
    logger.info(
        "task_continued_after_failure",
        task_id=str(task_id),
        skipped_node_id=str(skipped_node_id) if skipped_node_id is not None else None,
    )
    return task
