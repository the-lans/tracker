"""
Остановка и финализация согласуются даже при пересечении команд.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.tasks import lifecycle
from db.models.enums import TaskStatus
from db.models.tasks import Task
from services.errors import ConflictError
from services.manual_admission import close_manual_requests
from services.pipeline_orchestrator import CheckpointDecision, PipelineRunOutcome
from services.task_control import TaskControlCommand
from services.task_status import transition_task_status
from services.test_runs import cancel_task_runs
from tasks import session_worker as worker
from tests.factories import make_task, make_user
from tests.migration_support import run_alembic


@pytest_asyncio.fixture
async def committed_sessions(
    scratch_database: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    run_alembic(scratch_database, "upgrade", "head")
    engine = create_async_engine(scratch_database)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


class TestTaskCompletion:
    async def test_finalization_race(
        self,
        committed_sessions: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sessions = committed_sessions
        original_cancel = cancel_task_runs
        sent = AsyncMock()
        async with sessions() as api_session:
            owner = await make_user(api_session)
            task = await make_task(api_session, created_by=owner.id, status=TaskStatus.IN_PROGRESS)
            await api_session.commit()

            async def cancel_then_finalize(db: AsyncSession, identifier: uuid.UUID) -> None:
                await original_cancel(db, identifier)
                async with sessions() as worker_session:
                    await worker_session.execute(sa.text("SET LOCAL lock_timeout='200ms'"))
                    await close_manual_requests(worker_session, identifier)
                    await transition_task_status(
                        db_session=worker_session,
                        task_id=identifier,
                        from_status=TaskStatus.IN_PROGRESS,
                        to_status=TaskStatus.DONE,
                    )

            monkeypatch.setattr(lifecycle, "cancel_task_runs", cancel_then_finalize)
            monkeypatch.setattr(lifecycle, "_send_task_control", sent)
            with pytest.raises(ConflictError):
                await lifecycle.stop_task(task.id, api_session, owner)
            sent.assert_not_awaited()
            await api_session.refresh(task)
            assert task.status is TaskStatus.DONE

    async def test_stop_after_resume(self, monkeypatch: pytest.MonkeyPatch) -> None:
        task = Task(
            id=uuid.uuid4(),
            code="RR-TEST",
            status=TaskStatus.IN_PROGRESS,
            manual_requests_closed=False,
        )
        commands = [TaskControlCommand.INTERRUPT]
        pauses: list[bool] = []

        async def read(*_args: object) -> TaskControlCommand | None:
            return commands[0] if commands else None

        async def consume(*_args: object) -> bool:
            commands.clear()
            return True

        async def resume_then_complete() -> CheckpointDecision:
            pauses.append(True)
            if len(pauses) == 1:
                commands.append(TaskControlCommand.INTERRUPT)
                return CheckpointDecision.CONTINUE
            return CheckpointDecision.STOP

        control = SimpleNamespace(
            task=task,
            claude_session=object(),
            resume_paused=False,
            resolve_rebase_conflict_if_any=AsyncMock(return_value=True),
            workspace=Path("/tmp"),
            active_node_context=None,
            checkpoint=None,
            pause_after_node=None,
            redis_client=object(),
            recover_session=None,
            limit_gate=None,
            first_attempt=1,
            process_manual_queue=AsyncMock(),
            _stay_paused=resume_then_complete,
        )
        monkeypatch.setattr(
            worker, "run_pipeline", AsyncMock(return_value=PipelineRunOutcome(completed=True))
        )
        monkeypatch.setattr(worker, "close_manual_requests", AsyncMock())
        monkeypatch.setattr(worker, "read_task_control", read)
        monkeypatch.setattr(worker, "consume_task_control", consume)
        monkeypatch.setattr(worker, "first_unfinished_order_index", AsyncMock(return_value=0))
        monkeypatch.setattr(worker, "_finish_stopped_task", AsyncMock())
        pushed = AsyncMock()
        monkeypatch.setattr(worker, "push_task_workspace", pushed)
        outcome, resolved = await worker._run_connected_session(
            AsyncMock(),
            control=cast("worker._SessionControl", control),
            parent_summary=None,
            start_after_order_index=None,
        )
        await worker._settle_pipeline_run(
            db_session=AsyncMock(),
            task=task,
            outcome=outcome,
            rebase_resolved=resolved,
            repos_root=Path("/tmp"),
            redis_client=control.redis_client,
        )
        assert len(pauses) == 2
        assert outcome is not None
        assert outcome.stopped and not outcome.completed
        pushed.assert_not_awaited()
