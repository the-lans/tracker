"""
Общие индексируемые выборки идентичности и восстановления прогонов.
"""

import uuid
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.sql import Select

from db.models.test_runs import TestRun
from services.test_run_results import ACTIVE_RUN_STATUSES

RECOVERY_HEARTBEAT_SECONDS = 60
RECOVERY_BATCH_SIZE = 50


def identical_run(task_id: uuid.UUID, identity: str) -> Select[TestRun]:
    return sa.select(TestRun).where(TestRun.task_id == task_id, TestRun.identity == identity)


def due_gitlab_runs(now: datetime) -> Select[TestRun]:
    return (
        sa.select(TestRun)
        .where(
            TestRun.provider == "gitlab",
            TestRun.status.in_(ACTIVE_RUN_STATUSES),
            sa.or_(
                TestRun.cancel_requested.is_(True),
                TestRun.next_attempt_at.is_(None),
                TestRun.next_attempt_at <= now,
            ),
            sa.or_(
                TestRun.cancel_requested.is_(True),
                TestRun.heartbeat_at.is_(None),
                TestRun.heartbeat_at < now - timedelta(seconds=RECOVERY_HEARTBEAT_SECONDS),
            ),
        )
        .order_by(TestRun.next_attempt_at.asc().nullsfirst(), TestRun.id)
        .limit(RECOVERY_BATCH_SIZE)
        .with_for_update(skip_locked=True)
    )
