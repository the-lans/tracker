"""
Пропуск сбойного шага: границы задачи, ошибки запуска и повторная доставка.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa

from db.models.enums import NodeLogStatus, NodeLogTriggerType, TaskStatus
from db.models.logs import NodeLog
from db.models.pipelines import TaskNode
from services.failure_continuation import pause_after_failure
from services.task_status import first_unfinished_order_index
from tests.test_session_worker import _add_node, _make_task

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class TestFailureContinuation:
    @pytest.mark.parametrize("failure_index", [None, 0])
    async def test_startup_failure_preserves_first_node(
        self, db_session: AsyncSession, failure_index: int | None
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.FAILED)
        await _add_node(db_session, task, order_index=0)
        task.last_failed_order_index = failure_index
        await db_session.commit()
        result = await pause_after_failure(db_session, task_id=task.id, expected_failure_at=None)
        assert result is not None and result.status is TaskStatus.PAUSED
        assert await first_unfinished_order_index(db_session, task.id) == 0

    async def test_old_delivery_cannot_skip_new_failure(self, db_session: AsyncSession) -> None:
        task = await _make_task(db_session, status=TaskStatus.FAILED)
        node = await _add_node(db_session, task, order_index=0)
        task.last_failed_order_index = 0
        old = datetime.now(UTC)
        task.finished_at = old + timedelta(seconds=1)
        db_session.add(
            NodeLog(
                task_id=task.id,
                node_id=node.id,
                trigger_type=NodeLogTriggerType.PIPELINE,
                status=NodeLogStatus.FAILED,
            )
        )
        await db_session.commit()
        result = await pause_after_failure(
            db_session, task_id=task.id, expected_failure_at=old.isoformat()
        )
        assert result is None
        assert task.status is TaskStatus.FAILED
        binding = await db_session.scalar(sa.select(TaskNode).where(TaskNode.task_id == task.id))
        assert binding is not None and binding.is_enabled

    async def test_redelivery_is_noop(self, db_session: AsyncSession) -> None:
        task = await _make_task(db_session, status=TaskStatus.FAILED)
        node = await _add_node(db_session, task, order_index=0)
        task.last_failed_order_index = 0
        db_session.add(
            NodeLog(
                task_id=task.id,
                node_id=node.id,
                trigger_type=NodeLogTriggerType.PIPELINE,
                status=NodeLogStatus.FAILED,
            )
        )
        await db_session.commit()
        assert (
            await pause_after_failure(db_session, task_id=task.id, expected_failure_at=None)
            is not None
        )
        assert (
            await pause_after_failure(db_session, task_id=task.id, expected_failure_at=None) is None
        )
        assert task.status is TaskStatus.PAUSED
