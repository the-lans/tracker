from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import (
    LibraryPromptRunStatus,
    ManualRequestStatus,
    ManualRequestType,
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    TaskStatus,
)
from db.models.logs import AppLog, NodeLog
from db.models.pipelines import Node, Pipeline, TaskNode
from db.models.prompts import TaskLibraryPrompt, TaskManualRequestQueue
from db.models.tasks import Task
from services import task_status
from services.errors import ConflictError, ValidationError
from services.node_runs import SESSION_ERROR_MESSAGE
from services.notifications import NotificationEvent
from services.task_status import (
    PRE_LAUNCH_STATUSES,
    fail_task_after_error,
    first_unfinished_order_index,
    reset_task_run,
    transition_task_status,
)
from tests.factories import make_llm_account, make_task


async def _make_task(db_session: AsyncSession, *, status: TaskStatus = TaskStatus.NEW) -> Task:
    return await make_task(db_session, status=status)


class TestStopNotification:
    async def test_manual_stop_sends_stopped_notification(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[NotificationEvent] = []

        async def record(_session: AsyncSession, *, event: NotificationEvent, task: Task) -> None:
            events.append(event)

        monkeypatch.setattr(task_status, "notify_task_event", record)
        task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=task.status,
            to_status=TaskStatus.DONE,
            stopped_by_user=True,
        )
        assert events == [NotificationEvent.STOPPED]

    async def test_pause_sends_notification(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[NotificationEvent] = []

        async def record(_session: AsyncSession, *, event: NotificationEvent, task: Task) -> None:
            events.append(event)

        monkeypatch.setattr(task_status, "notify_task_event", record)
        task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=task.status,
            to_status=TaskStatus.PAUSED,
        )
        assert events == [NotificationEvent.PAUSED]


async def _add_enabled_node(db_session: AsyncSession, task: Task, *, order_index: int) -> Node:
    pipeline = await db_session.get(Pipeline, task.pipeline_id) if task.pipeline_id else None
    if pipeline is None:
        pipeline = Pipeline(name="p", is_archived=False, created_by=task.created_by)
        db_session.add(pipeline)
        await db_session.flush()
        task.pipeline_id = pipeline.id
        await db_session.flush()
    node = Node(
        created_by=task.created_by,
        pipeline_id=pipeline.id,
        order_index=order_index,
        name=f"n{order_index}",
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="x",
        timeout_seconds=60,
        max_retries=3,
        retry_base_delay_seconds=1,
        is_skipped=False,
        is_library_item=False,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()
    db_session.add(
        TaskNode(task_id=task.id, node_id=node.id, order_index=order_index, is_enabled=True),
    )
    await db_session.flush()
    return node


@pytest.mark.parametrize(
    ("from_status", "to_status"),
    [
        (TaskStatus.NEW, TaskStatus.QUEUED),
        (TaskStatus.QUEUED, TaskStatus.IN_PROGRESS),
        (TaskStatus.QUEUED, TaskStatus.NEW),
        (TaskStatus.IN_PROGRESS, TaskStatus.PAUSED),
        (TaskStatus.PAUSED, TaskStatus.IN_PROGRESS),
        (TaskStatus.PAUSED, TaskStatus.REBASE_CONFLICT),
        (TaskStatus.IN_PROGRESS, TaskStatus.PLAN_REVIEW),
        (TaskStatus.IN_PROGRESS, TaskStatus.AWAITING_INPUT),
        (TaskStatus.IN_PROGRESS, TaskStatus.REBASE_CONFLICT),
        (TaskStatus.PLAN_REVIEW, TaskStatus.IN_PROGRESS),
        (TaskStatus.AWAITING_INPUT, TaskStatus.IN_PROGRESS),
        (TaskStatus.PAUSED, TaskStatus.PLAN_REVIEW),
        (TaskStatus.PAUSED, TaskStatus.AWAITING_INPUT),
        (TaskStatus.PLAN_REVIEW, TaskStatus.PAUSED),
        (TaskStatus.AWAITING_INPUT, TaskStatus.PAUSED),
        (TaskStatus.REBASE_CONFLICT, TaskStatus.IN_PROGRESS),
        (TaskStatus.FAILED, TaskStatus.IN_PROGRESS),
        (TaskStatus.IN_PROGRESS, TaskStatus.AWAITING_LIMIT),
        (TaskStatus.PAUSED, TaskStatus.AWAITING_LIMIT),
        (TaskStatus.REBASE_CONFLICT, TaskStatus.AWAITING_LIMIT),
        (TaskStatus.REFINING, TaskStatus.AWAITING_LIMIT),
        (TaskStatus.AWAITING_LIMIT, TaskStatus.IN_PROGRESS),
        (TaskStatus.AWAITING_LIMIT, TaskStatus.PAUSED),
        (TaskStatus.AWAITING_LIMIT, TaskStatus.REBASE_CONFLICT),
        (TaskStatus.AWAITING_LIMIT, TaskStatus.REFINING),
    ],
)
async def test_allowed_transitions_succeed(
    db_session: AsyncSession,
    from_status: TaskStatus,
    to_status: TaskStatus,
) -> None:
    task = await _make_task(db_session, status=from_status)

    updated = await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=from_status,
        to_status=to_status,
    )

    assert updated.status is to_status


@pytest.mark.parametrize(
    ("from_status", "to_status"),
    [
        (TaskStatus.NEW, TaskStatus.IN_PROGRESS),
        (TaskStatus.DONE, TaskStatus.IN_PROGRESS),
        (TaskStatus.IN_PROGRESS, TaskStatus.NEW),
        (TaskStatus.QUEUED, TaskStatus.DONE),
        (TaskStatus.PAUSED, TaskStatus.DONE),
        (TaskStatus.NEW, TaskStatus.PAUSED),
        (TaskStatus.REBASE_CONFLICT, TaskStatus.DONE),
        (TaskStatus.PLAN_REVIEW, TaskStatus.REBASE_CONFLICT),
        (TaskStatus.AWAITING_INPUT, TaskStatus.DONE),
        (TaskStatus.QUEUED, TaskStatus.AWAITING_LIMIT),
        (TaskStatus.PLAN_REVIEW, TaskStatus.AWAITING_LIMIT),
        (TaskStatus.AWAITING_LIMIT, TaskStatus.DONE),
        (TaskStatus.AWAITING_LIMIT, TaskStatus.NEW),
    ],
)
async def test_disallowed_transitions_are_rejected(
    db_session: AsyncSession,
    from_status: TaskStatus,
    to_status: TaskStatus,
) -> None:
    task = await _make_task(db_session, status=from_status)

    with pytest.raises(ValidationError):
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=from_status,
            to_status=to_status,
        )


async def test_extra_values_are_written_in_the_same_update(db_session: AsyncSession) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    task.auto_start_enabled = True
    await db_session.flush()

    updated = await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.QUEUED,
        to_status=TaskStatus.NEW,
        extra_values={"auto_start_enabled": False},
    )

    assert updated.status is TaskStatus.NEW
    assert updated.auto_start_enabled is False


@pytest.mark.parametrize("from_status", [TaskStatus.PAUSED, TaskStatus.REBASE_CONFLICT])
async def test_failed_reachable_from_paused_and_rebase_conflict(
    db_session: AsyncSession,
    from_status: TaskStatus,
) -> None:
    task = await _make_task(db_session, status=from_status)

    updated = await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=from_status,
        to_status=TaskStatus.FAILED,
        failed_order_index=1,
    )

    assert updated.status is TaskStatus.FAILED
    assert updated.last_failed_order_index == 1


async def test_compare_and_swap_rejects_stale_from_status(db_session: AsyncSession) -> None:
    task = await _make_task(db_session, status=TaskStatus.NEW)
    # Кто-то другой уже перевёл задачу в queued до нас.
    await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.NEW,
        to_status=TaskStatus.QUEUED,
    )

    with pytest.raises(ConflictError):
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.NEW,
            to_status=TaskStatus.QUEUED,
        )


async def test_failed_transition_requires_order_index(db_session: AsyncSession) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)

    with pytest.raises(ValidationError):
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.IN_PROGRESS,
            to_status=TaskStatus.FAILED,
        )


async def test_failed_transition_records_order_index(db_session: AsyncSession) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)

    updated = await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.IN_PROGRESS,
        to_status=TaskStatus.FAILED,
        failed_order_index=2,
    )

    assert updated.last_failed_order_index == 2


async def test_done_transition_blocked_until_all_enabled_nodes_succeed(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
    node_a = await _add_enabled_node(db_session, task, order_index=0)
    await _add_enabled_node(db_session, task, order_index=1)
    db_session.add(
        NodeLog(
            task_id=task.id,
            node_id=node_a.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.SUCCESS,
        ),
    )
    await db_session.flush()

    with pytest.raises(ValidationError):
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.IN_PROGRESS,
            to_status=TaskStatus.DONE,
        )


async def test_done_transition_succeeds_when_all_enabled_nodes_succeeded(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
    node_a = await _add_enabled_node(db_session, task, order_index=0)
    node_b = await _add_enabled_node(db_session, task, order_index=1)
    for node in (node_a, node_b):
        db_session.add(
            NodeLog(
                task_id=task.id,
                node_id=node.id,
                trigger_type=NodeLogTriggerType.PIPELINE,
                status=NodeLogStatus.SUCCESS,
            ),
        )
    await db_session.flush()

    updated = await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.IN_PROGRESS,
        to_status=TaskStatus.DONE,
    )

    assert updated.status is TaskStatus.DONE


async def test_done_transition_succeeds_trivially_with_no_enabled_nodes(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)

    updated = await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.IN_PROGRESS,
        to_status=TaskStatus.DONE,
    )

    assert updated.status is TaskStatus.DONE


async def _log_success(db_session: AsyncSession, task: Task, node: Node) -> None:
    db_session.add(
        NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.SUCCESS,
        ),
    )
    await db_session.flush()


async def test_first_unfinished_order_index_points_to_first_node_without_success(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
    first = await _add_enabled_node(db_session, task, order_index=0)
    await _add_enabled_node(db_session, task, order_index=1)
    await _log_success(db_session, task, first)

    assert await first_unfinished_order_index(db_session, task.id) == 1


async def test_first_unfinished_order_index_is_past_last_node_when_all_succeeded(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
    for order_index in (0, 3):
        node = await _add_enabled_node(db_session, task, order_index=order_index)
        await _log_success(db_session, task, node)

    # Сбой после всех нод (например, при пуше): перезапуск нод не повторяет.
    assert await first_unfinished_order_index(db_session, task.id) == 4


@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.IN_PROGRESS,
        TaskStatus.AWAITING_INPUT,
        TaskStatus.PAUSED,
        TaskStatus.REBASE_CONFLICT,
    ],
)
async def test_fail_task_after_error_fails_task_and_closes_running_logs(
    db_session: AsyncSession,
    status: TaskStatus,
) -> None:
    task = await _make_task(db_session, status=status)
    node = await _add_enabled_node(db_session, task, order_index=2)
    running_log = NodeLog(
        task_id=task.id,
        node_id=node.id,
        trigger_type=NodeLogTriggerType.PIPELINE,
        status=NodeLogStatus.RUNNING,
    )
    db_session.add(running_log)
    await db_session.commit()

    await fail_task_after_error(db_session, task_id=task.id, error=RuntimeError("SDK упал"))

    await db_session.refresh(task)
    await db_session.refresh(running_log)
    assert task.status is TaskStatus.FAILED
    assert task.last_failed_order_index == 2
    assert running_log.status is NodeLogStatus.FAILED
    assert running_log.error_message == SESSION_ERROR_MESSAGE
    app_logs = (
        (await db_session.execute(sa.select(AppLog).where(AppLog.task_id == task.id)))
        .scalars()
        .all()
    )
    assert ["SDK упал" in log.message for log in app_logs] == [True]


async def test_fail_task_after_error_leaves_terminal_task_untouched(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.DONE)
    await db_session.commit()

    await fail_task_after_error(db_session, task_id=task.id, error=RuntimeError("поздно"))

    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE


class TestFailTaskClosesManualRun:
    async def test_closes_request_and_prompt(
        self,
        db_session: AsyncSession,
    ) -> None:
        """
        Иначе `processing`-запрос и «выполняется» у промта библиотеки висели
        бы вечно: очередь берёт только `queued`.
        """
        task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
        node = await _add_enabled_node(db_session, task, order_index=0)
        request = TaskManualRequestQueue(
            task_id=task.id,
            request_type=ManualRequestType.LIBRARY_PROMPT,
            node_id=node.id,
            requested_by=task.created_by,
            status=ManualRequestStatus.PROCESSING,
            requested_at=datetime.now(UTC),
        )
        library_prompt = TaskLibraryPrompt(
            task_id=task.id,
            node_id=node.id,
            added_by=task.created_by,
            last_run_status=LibraryPromptRunStatus.RUNNING,
        )
        db_session.add_all([request, library_prompt])
        await db_session.commit()

        await fail_task_after_error(db_session, task_id=task.id, error=RuntimeError("SDK упал"))

        await db_session.refresh(request)
        await db_session.refresh(library_prompt)
        assert request.status is ManualRequestStatus.DONE
        assert request.processed_at is not None
        assert library_prompt.last_run_status is LibraryPromptRunStatus.FAILED
        assert library_prompt.last_run_at is not None


class TestRunAfterReset:
    """
    Раздел 14.2 «Вернуть в новые»: выполнения нод прошлого прогона не
    засчитываются новому — ни точкой перезапуска, ни переходом в `done`.
    """

    async def _done_then_reset(self, db_session: AsyncSession) -> tuple[Task, list[Node]]:
        task = await _make_task(db_session, status=TaskStatus.DONE)
        nodes = [await _add_enabled_node(db_session, task, order_index=index) for index in (0, 1)]
        earlier = datetime.now(UTC) - timedelta(hours=1)
        for node in nodes:
            db_session.add(
                NodeLog(
                    task_id=task.id,
                    node_id=node.id,
                    trigger_type=NodeLogTriggerType.PIPELINE,
                    status=NodeLogStatus.SUCCESS,
                    started_at=earlier,
                ),
            )
        await db_session.flush()
        await reset_task_run(db_session, task_id=task.id)
        return task, nodes

    async def test_current_llm_account_cleared(self, db_session: AsyncSession) -> None:
        task = await _make_task(db_session, status=TaskStatus.DONE)
        account = await make_llm_account(db_session, owner_id=task.created_by)
        task.current_llm_account_id = account.id
        await db_session.flush()

        reset = await reset_task_run(db_session, task_id=task.id)

        assert reset.current_llm_account_id is None

    async def test_restart_point_ignores_previous_run(self, db_session: AsyncSession) -> None:
        task, _ = await self._done_then_reset(db_session)

        assert await first_unfinished_order_index(db_session, task.id) == 0

    async def test_done_needs_success_in_current_run(self, db_session: AsyncSession) -> None:
        task, nodes = await self._done_then_reset(db_session)
        await db_session.execute(
            sa.update(Task).where(Task.id == task.id).values(status=TaskStatus.IN_PROGRESS),
        )

        with pytest.raises(ValidationError):
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.DONE,
            )

        for node in nodes:
            db_session.add(
                NodeLog(
                    task_id=task.id,
                    node_id=node.id,
                    trigger_type=NodeLogTriggerType.PIPELINE,
                    status=NodeLogStatus.SUCCESS,
                    started_at=datetime.now(UTC),
                ),
            )
        await db_session.flush()
        updated = await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.IN_PROGRESS,
            to_status=TaskStatus.DONE,
        )
        assert updated.status is TaskStatus.DONE


class TestArchiveTransitions:
    """
    Раздел 14.2: архив — из итога прогона, из архива — только в статус до запуска.
    """

    @pytest.mark.parametrize(
        ("from_status", "to_status"),
        [
            (TaskStatus.DONE, TaskStatus.ARCHIVED),
            (TaskStatus.FAILED, TaskStatus.ARCHIVED),
            *((TaskStatus.ARCHIVED, status) for status in PRE_LAUNCH_STATUSES),
        ],
    )
    async def test_allowed(
        self,
        db_session: AsyncSession,
        from_status: TaskStatus,
        to_status: TaskStatus,
    ) -> None:
        task = await make_task(db_session, status=from_status)

        updated = await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=from_status,
            to_status=to_status,
        )

        assert updated.status is to_status

    @pytest.mark.parametrize(
        ("from_status", "to_status"),
        [
            (TaskStatus.ARCHIVED, TaskStatus.IN_PROGRESS),
            (TaskStatus.ARCHIVED, TaskStatus.DONE),
            (TaskStatus.ARCHIVED, TaskStatus.QUEUED),
            (TaskStatus.IN_PROGRESS, TaskStatus.ARCHIVED),
            (TaskStatus.NEW, TaskStatus.ARCHIVED),
            (TaskStatus.AWAITING_LIMIT, TaskStatus.ARCHIVED),
        ],
    )
    async def test_rejected(
        self,
        db_session: AsyncSession,
        from_status: TaskStatus,
        to_status: TaskStatus,
    ) -> None:
        task = await make_task(db_session, status=from_status)

        with pytest.raises(ValidationError):
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=from_status,
                to_status=to_status,
            )

    async def test_reset_from_archive(self, db_session: AsyncSession) -> None:
        task = await make_task(
            db_session,
            status=TaskStatus.ARCHIVED,
            archived_from_status=TaskStatus.DONE,
        )

        reset = await reset_task_run(db_session, task_id=task.id, to_status=TaskStatus.READY)

        assert reset.status is TaskStatus.READY
        assert reset.reset_at is not None


class TestFinishedAt:
    """
    Раздел 3.1 `tasks.finished_at`: от него считаются сроки архива и очистки.
    """

    @pytest.mark.parametrize(
        ("to_status", "failed_order_index"),
        [(TaskStatus.DONE, None), (TaskStatus.FAILED, 0)],
    )
    async def test_set_by_final_status(
        self,
        db_session: AsyncSession,
        to_status: TaskStatus,
        failed_order_index: int | None,
    ) -> None:
        task = await make_task(db_session, status=TaskStatus.IN_PROGRESS)
        before = datetime.now(UTC)

        updated = await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.IN_PROGRESS,
            to_status=to_status,
            failed_order_index=failed_order_index,
        )

        assert updated.finished_at is not None
        assert updated.finished_at >= before

    async def test_kept_in_archive(self, db_session: AsyncSession) -> None:
        finished_at = datetime.now(UTC) - timedelta(days=20)
        task = await make_task(db_session, status=TaskStatus.DONE, finished_at=finished_at)

        updated = await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.DONE,
            to_status=TaskStatus.ARCHIVED,
        )

        assert updated.finished_at == finished_at

    @pytest.mark.parametrize(
        ("from_status", "to_status"),
        [
            (TaskStatus.ARCHIVED, TaskStatus.NEW),
            (TaskStatus.DONE, TaskStatus.READY),
            (TaskStatus.FAILED, TaskStatus.IN_PROGRESS),
        ],
    )
    async def test_cleared_by_new_run(
        self,
        db_session: AsyncSession,
        from_status: TaskStatus,
        to_status: TaskStatus,
    ) -> None:
        now = datetime.now(UTC)
        task = await make_task(
            db_session,
            status=from_status,
            finished_at=now,
            archived_at=now,
            archived_from_status=TaskStatus.DONE,
            session_cleaned_at=now,
            artifacts_cleaned_at=now,
        )

        updated = await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=from_status,
            to_status=to_status,
        )

        assert (
            updated.finished_at,
            updated.archived_at,
            updated.archived_from_status,
            updated.session_cleaned_at,
            updated.artifacts_cleaned_at,
        ) == (None, None, None, None, None)
