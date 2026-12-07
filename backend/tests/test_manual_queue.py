import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from claude_agent_sdk import AssistantMessage, Message, TextBlock
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.models.enums import (
    LibraryPromptRunStatus,
    ManualRequestStatus,
    ManualRequestType,
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    ScriptLanguage,
    TaskStatus,
)
from db.models.env_vars import TaskEnvVariable
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.prompts import TaskLibraryPrompt, TaskManualRequestQueue
from db.models.tasks import Task
from services.crypto import encrypt
from services.distributed_lock import acquire_task_operation_lock
from services.errors import ConflictError, ValidationError
from services.llm_account_choice import LlmLimitWaitError
from services.manual_queue import (
    LIBRARY_FORBIDDEN_NODE_TYPES,
    MANUAL_QUEUE_LOCK_OPERATION,
    cancel_manual_request,
    enqueue_freeform_prompt_run,
    enqueue_library_prompt_run,
    expire_stale_manual_queue_requests,
    process_manual_queue_once,
)
from services.task_control import (
    TaskControlCommand,
    is_manual_stop_requested,
    request_manual_stop,
    request_task_control,
)
from tests.factories import make_llm_account, make_task, make_user, set_execution_settings
from tests.fakes import FakeClaudeAgentClient, make_assistant_error, make_result_message

_GENEROUS_TIMEOUT_SECONDS = 30
_LIBRARY_PROMPT_TEXT = "библиотечный промт"


async def _make_task(db_session: AsyncSession) -> tuple[Task, uuid.UUID]:
    user = await make_user(db_session)
    task = await make_task(
        db_session,
        created_by=user.id,
        status=TaskStatus.IN_PROGRESS,
        llm_account_id=(await make_llm_account(db_session, owner_id=user.id)).id,
    )
    return task, user.id


async def _make_library_node(
    db_session: AsyncSession,
    *,
    created_by: uuid.UUID,
    node_type: NodeType = NodeType.PLAIN_PROMPT,
    prompt_template: str | None = "библиотечный промт",
) -> Node:
    await set_execution_settings(db_session, timeout_seconds=_GENEROUS_TIMEOUT_SECONDS)
    node = Node(
        created_by=created_by,
        name="library-node",
        node_type=node_type,
        prompt_template=prompt_template if node_type is NodeType.PLAIN_PROMPT else None,
        command_invocation="/do-thing" if node_type is NodeType.SLASH_COMMAND else None,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        max_retries=3,
        retry_base_delay_seconds=0,
        is_skipped=False,
        is_library_item=True,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()
    return node


async def _node_logs_for(db_session: AsyncSession, task_id: uuid.UUID) -> list[NodeLog]:
    stmt = sa.select(NodeLog).where(NodeLog.task_id == task_id).order_by(NodeLog.started_at)
    return list((await db_session.execute(stmt)).scalars().all())


async def test_enqueue_library_prompt_run_creates_queued_request(db_session: AsyncSession) -> None:
    task, user_id = await _make_task(db_session)
    node = await _make_library_node(db_session, created_by=user_id)
    task_library_prompt = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
    db_session.add(task_library_prompt)
    await db_session.flush()

    request = await enqueue_library_prompt_run(
        db_session,
        task_library_prompt=task_library_prompt,
        node=node,
        requested_by=user_id,
    )

    assert request.status is ManualRequestStatus.QUEUED
    assert request.request_type is ManualRequestType.LIBRARY_PROMPT
    assert task_library_prompt.last_run_status is LibraryPromptRunStatus.QUEUED


@pytest.mark.parametrize("node_type", sorted(LIBRARY_FORBIDDEN_NODE_TYPES))
async def test_enqueue_library_prompt_run_rejects_forbidden_node_types(
    db_session: AsyncSession,
    node_type: NodeType,
) -> None:
    task, user_id = await _make_task(db_session)
    node = await _make_library_node(
        db_session,
        created_by=user_id,
        node_type=node_type,
        prompt_template=None,
    )
    task_library_prompt = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
    db_session.add(task_library_prompt)
    await db_session.flush()

    with pytest.raises(ValidationError):
        await enqueue_library_prompt_run(
            db_session,
            task_library_prompt=task_library_prompt,
            node=node,
            requested_by=user_id,
        )


async def test_enqueue_freeform_prompt_run_creates_queued_request(db_session: AsyncSession) -> None:
    task, user_id = await _make_task(db_session)

    request = await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="Проверь {{task.code}}",
        requested_by=user_id,
    )

    assert request.status is ManualRequestStatus.QUEUED
    assert request.request_type is ManualRequestType.FREEFORM_PROMPT


async def test_enqueue_freeform_prompt_run_rejects_node_variables(db_session: AsyncSession) -> None:
    task, user_id = await _make_task(db_session)

    with pytest.raises(ValidationError):
        await enqueue_freeform_prompt_run(
            db_session,
            task_id=task.id,
            raw_prompt_text="Используй {{node.script_output}}",
            requested_by=user_id,
        )


async def test_cancel_manual_request_succeeds_when_queued(db_session: AsyncSession) -> None:
    task, user_id = await _make_task(db_session)
    request = await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="привет",
        requested_by=user_id,
    )

    await cancel_manual_request(db_session, request)

    assert request.status is ManualRequestStatus.CANCELLED


@pytest.mark.parametrize(
    "status",
    [ManualRequestStatus.PROCESSING, ManualRequestStatus.DONE, ManualRequestStatus.CANCELLED],
)
async def test_cancel_manual_request_rejects_when_not_queued(
    db_session: AsyncSession,
    status: ManualRequestStatus,
) -> None:
    task, user_id = await _make_task(db_session)
    request = TaskManualRequestQueue(
        task_id=task.id,
        request_type=ManualRequestType.FREEFORM_PROMPT,
        raw_prompt_text="привет",
        requested_by=user_id,
        status=status,
    )
    db_session.add(request)
    await db_session.flush()

    with pytest.raises(ConflictError):
        await cancel_manual_request(db_session, request)


async def test_process_manual_queue_once_returns_zero_when_empty(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, _user_id = await _make_task(db_session)
    session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

    processed = await process_manual_queue_once(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        redis_client=redis_client,
    )

    assert processed == 0


async def test_process_manual_queue_once_runs_library_prompt_and_updates_status(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, user_id = await _make_task(db_session)
    node = await _make_library_node(db_session, created_by=user_id)
    task_library_prompt = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
    db_session.add(task_library_prompt)
    await db_session.flush()
    await enqueue_library_prompt_run(
        db_session,
        task_library_prompt=task_library_prompt,
        node=node,
        requested_by=user_id,
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    processed = await process_manual_queue_once(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        redis_client=redis_client,
    )

    assert processed == 1
    assert task_library_prompt.last_run_status is LibraryPromptRunStatus.SUCCESS
    logs = await _node_logs_for(db_session, task.id)
    assert len(logs) == 1
    assert logs[0].trigger_type is NodeLogTriggerType.LIBRARY_MANUAL
    assert logs[0].status is NodeLogStatus.SUCCESS


async def test_process_manual_queue_once_marks_library_prompt_failed_on_error(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, user_id = await _make_task(db_session)
    node = await _make_library_node(db_session, created_by=user_id)
    task_library_prompt = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
    db_session.add(task_library_prompt)
    await db_session.flush()
    await enqueue_library_prompt_run(
        db_session,
        task_library_prompt=task_library_prompt,
        node=node,
        requested_by=user_id,
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message(is_error=True)]])
    session = ClaudeCodeSession(client=fake)

    await process_manual_queue_once(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        redis_client=redis_client,
    )

    assert task_library_prompt.last_run_status is LibraryPromptRunStatus.FAILED
    # Раздел 7.4/11.7: без retry — ровно одна попытка.
    assert len(fake.queries) == 1


async def test_process_manual_queue_once_runs_freeform_prompt(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, user_id = await _make_task(db_session)
    await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="привет из свободного поля",
        requested_by=user_id,
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    processed = await process_manual_queue_once(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        redis_client=redis_client,
    )

    assert processed == 1
    logs = await _node_logs_for(db_session, task.id)
    assert logs[0].trigger_type is NodeLogTriggerType.FREEFORM_MANUAL
    assert logs[0].node_id is None
    assert fake.queries == ["привет из свободного поля"]


async def test_process_manual_queue_once_processes_fifo_by_requested_at(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, user_id = await _make_task(db_session)
    await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="первый",
        requested_by=user_id,
    )
    await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="второй",
        requested_by=user_id,
    )
    fake = FakeClaudeAgentClient(
        messages_per_query=[[make_result_message()], [make_result_message()]],
    )
    session = ClaudeCodeSession(client=fake)

    processed = await process_manual_queue_once(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        redis_client=redis_client,
    )

    assert processed == 2
    assert fake.queries == ["первый", "второй"]


async def test_process_manual_queue_once_backs_off_when_lock_already_held(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, user_id = await _make_task(db_session)
    await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="привет",
        requested_by=user_id,
    )
    session = ClaudeCodeSession(
        client=FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    )

    async with acquire_task_operation_lock(
        redis_client,
        task_id=task.id,
        operation=MANUAL_QUEUE_LOCK_OPERATION,
    ):
        processed = await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=session,
            repos_path=tmp_path,
            redis_client=redis_client,
        )

    assert processed == 0


async def test_expire_stale_manual_queue_requests_cancels_old_queued(
    db_session: AsyncSession,
) -> None:
    task, user_id = await _make_task(db_session)
    stale = await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="старый",
        requested_by=user_id,
    )
    stale.requested_at = datetime.now(UTC) - timedelta(hours=2)
    await db_session.flush()
    fresh = await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="свежий",
        requested_by=user_id,
    )
    # Сессии больше нет — запрос никто не обработает.
    task.status = TaskStatus.FAILED
    await db_session.flush()

    expired_ids = await expire_stale_manual_queue_requests(
        db_session,
        older_than=datetime.now(UTC) - timedelta(hours=1),
    )

    assert expired_ids == [stale.id]
    assert stale.status is ManualRequestStatus.CANCELLED
    assert fresh.status is ManualRequestStatus.QUEUED


class TestExpireStaleRequests:
    """Раздел 17.4: повторный запуск отмены уже отменённый запрос не трогает."""

    async def test_notifies_once(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        notified: list[uuid.UUID] = []

        async def record(_db: AsyncSession, *, task: Task, **_kwargs: object) -> None:
            notified.append(task.id)

        monkeypatch.setattr("services.manual_queue.notify_task_event", record)
        task, user_id = await _make_task(db_session)
        stale = await enqueue_freeform_prompt_run(
            db_session,
            task_id=task.id,
            raw_prompt_text="старый",
            requested_by=user_id,
        )
        stale.requested_at = datetime.now(UTC) - timedelta(hours=2)
        task.status = TaskStatus.FAILED
        await db_session.flush()
        older_than = datetime.now(UTC) - timedelta(hours=1)

        first = await expire_stale_manual_queue_requests(db_session, older_than=older_than)
        second = await expire_stale_manual_queue_requests(db_session, older_than=older_than)

        assert first == [stale.id]
        assert second == []
        assert notified == [task.id]

    @pytest.mark.parametrize(
        "status",
        [
            TaskStatus.QUEUED,
            TaskStatus.IN_PROGRESS,
            TaskStatus.PAUSED,
            TaskStatus.AWAITING_INPUT,
            TaskStatus.AWAITING_LIMIT,
        ],
    )
    async def test_live_session_keeps_request(
        self,
        db_session: AsyncSession,
        status: TaskStatus,
    ) -> None:
        """Запрос за долгой нодой или решением пользователя не «зависший»."""
        task, user_id = await _make_task(db_session)
        request = await enqueue_freeform_prompt_run(
            db_session,
            task_id=task.id,
            raw_prompt_text="ждёт своей очереди",
            requested_by=user_id,
        )
        request.requested_at = datetime.now(UTC) - timedelta(hours=2)
        task.status = status
        await db_session.flush()

        expired = await expire_stale_manual_queue_requests(
            db_session,
            older_than=datetime.now(UTC) - timedelta(hours=1),
        )

        assert expired == []
        assert request.status is ManualRequestStatus.QUEUED


async def test_expire_stale_manual_queue_requests_ignores_non_queued(
    db_session: AsyncSession,
) -> None:
    task, user_id = await _make_task(db_session)
    request = await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="уже обработан",
        requested_by=user_id,
    )
    request.requested_at = datetime.now(UTC) - timedelta(hours=2)
    request.status = ManualRequestStatus.DONE
    await db_session.flush()

    expired_ids = await expire_stale_manual_queue_requests(
        db_session,
        older_than=datetime.now(UTC) - timedelta(hours=1),
    )

    assert expired_ids == []


async def _enqueue_library_run(
    db_session: AsyncSession,
) -> tuple[Task, TaskLibraryPrompt, TaskManualRequestQueue]:
    task, user_id = await _make_task(db_session)
    node = await _make_library_node(db_session, created_by=user_id)
    task_library_prompt = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
    db_session.add(task_library_prompt)
    await db_session.flush()
    request = await enqueue_library_prompt_run(
        db_session,
        task_library_prompt=task_library_prompt,
        node=node,
        requested_by=user_id,
    )
    return task, task_library_prompt, request


class TestLibraryPromptAfterCancel:
    """Раздел 7.3: отменённый запрос не оставляет промт «в очереди»."""

    async def test_duplicate_run_is_rejected(self, db_session: AsyncSession) -> None:
        task, prompt, _request = await _enqueue_library_run(db_session)
        node = await db_session.get(Node, prompt.node_id)
        assert node is not None
        with pytest.raises(ConflictError, match="уже выполняется"):
            await enqueue_library_prompt_run(
                db_session,
                task_library_prompt=prompt,
                node=node,
                requested_by=task.created_by,
            )

    async def test_cancel_marks_stopped(self, db_session: AsyncSession) -> None:
        _task, task_library_prompt, request = await _enqueue_library_run(db_session)

        await cancel_manual_request(db_session, request)

        await db_session.refresh(task_library_prompt)
        assert task_library_prompt.last_run_status is LibraryPromptRunStatus.STOPPED

    async def test_other_request_keeps_queued(self, db_session: AsyncSession) -> None:
        task, task_library_prompt, first = await _enqueue_library_run(db_session)
        node = await db_session.get(Node, task_library_prompt.node_id)
        assert node is not None
        # Очереди, созданные до запрета повторного запуска, остаются совместимыми.
        db_session.add(
            TaskManualRequestQueue(
                task_id=task.id,
                request_type=ManualRequestType.LIBRARY_PROMPT,
                node_id=node.id,
                requested_by=task.created_by,
                status=ManualRequestStatus.QUEUED,
                requested_at=datetime.now(UTC),
            )
        )
        await db_session.flush()

        await cancel_manual_request(db_session, first)

        await db_session.refresh(task_library_prompt)
        assert task_library_prompt.last_run_status is LibraryPromptRunStatus.QUEUED

    async def test_expired_marks_stopped(self, db_session: AsyncSession) -> None:
        task, task_library_prompt, request = await _enqueue_library_run(db_session)
        request.requested_at = datetime.now(UTC) - timedelta(hours=2)
        task.status = TaskStatus.FAILED
        await db_session.flush()

        await expire_stale_manual_queue_requests(
            db_session,
            older_than=datetime.now(UTC) - timedelta(hours=1),
        )

        await db_session.refresh(task_library_prompt)
        assert task_library_prompt.last_run_status is LibraryPromptRunStatus.STOPPED


async def test_library_prompt_is_marked_running_while_executing(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, task_library_prompt, _request = await _enqueue_library_run(db_session)
    seen: list[LibraryPromptRunStatus] = []

    async def record_status() -> None:
        seen.append(task_library_prompt.last_run_status)

    fake = FakeClaudeAgentClient(
        messages_per_query=[[make_result_message()]],
        on_query=record_status,
    )

    await process_manual_queue_once(
        db_session,
        task=task,
        claude_session=ClaudeCodeSession(client=fake),
        repos_path=tmp_path,
        redis_client=redis_client,
    )

    assert seen == [LibraryPromptRunStatus.RUNNING]
    assert task_library_prompt.last_run_status is LibraryPromptRunStatus.SUCCESS


class TestLibraryScriptEnv:
    """Раздел 11.4: переменные задачи — и в скрипт из библиотеки."""

    async def test_gets_task_env(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
    ) -> None:
        task, user_id = await _make_task(db_session)
        node = await _make_library_node(db_session, created_by=user_id, node_type=NodeType.SCRIPT)
        node.script_language = ScriptLanguage.PYTHON
        node.script_content = "import os\nprint(os.environ['API_URL'])"
        task_library_prompt = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
        db_session.add_all(
            [
                task_library_prompt,
                TaskEnvVariable(
                    task_id=task.id,
                    key="API_URL",
                    value_encrypted=encrypt("из задачи"),
                ),
            ],
        )
        await db_session.flush()
        await enqueue_library_prompt_run(
            db_session,
            task_library_prompt=task_library_prompt,
            node=node,
            requested_by=user_id,
        )

        await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[])),
            repos_path=tmp_path,
            redis_client=redis_client,
        )

        logs = await _node_logs_for(db_session, task.id)
        assert (logs[0].script_stdout or "").strip() == "из задачи"


class TestSdkFailureLogged:
    """Раздел 17.2: постоянная ошибка SDK у промта из библиотеки — в `app_logs`."""

    async def test_permanent_error(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        logged: list[object] = []

        async def record(**kwargs: object) -> None:
            logged.append(kwargs["task_id"])

        monkeypatch.setattr("services.nodes.dispatch.write_app_log", record)
        task, _task_library_prompt, _request = await _enqueue_library_run(db_session)
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    make_assistant_error("authentication_failed"),
                    make_result_message(is_error=True),
                ],
            ],
        )

        await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            redis_client=redis_client,
        )

        assert logged == [task.id]


class TestStopKeepsPartialReply:
    """Раздел 6.4: полученная до «■ Остановить» часть ответа не теряется."""

    async def test_library_prompt(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
    ) -> None:
        task, _task_library_prompt, request = await _enqueue_library_run(db_session)
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text="успел ответить")], model="claude"),
                    make_result_message(),
                ],
            ],
        )
        fake.message_delay_seconds = 1.0

        async def press_stop() -> None:
            await asyncio.sleep(1.5)
            await request_manual_stop(redis_client, task.id, request.id)
            fake.message_delay_seconds = 0

        presser = asyncio.ensure_future(press_stop())
        await asyncio.wait_for(
            process_manual_queue_once(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                redis_client=redis_client,
            ),
            timeout=10,
        )
        await presser

        [log] = await _node_logs_for(db_session, task.id)
        assert log.status is NodeLogStatus.STOPPED
        assert log.llm_output_text == "успел ответить"


@pytest.mark.parametrize("stop_whole_task", [False, True])
async def test_stop_button_interrupts_running_library_prompt(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
    stop_whole_task: bool,
) -> None:
    """Раздел 7.3: ■ для running-промта; раздел 14.2: «Остановить» задачу
    прерывает и выполняющийся ручной запрос."""
    task, task_library_prompt, request = await _enqueue_library_run(db_session)
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    fake.message_delay_seconds = 30

    async def press_stop() -> None:
        await asyncio.sleep(0.3)
        if stop_whole_task:
            await request_task_control(redis_client, task.id, TaskControlCommand.STOP)
        else:
            await request_manual_stop(redis_client, task.id, request.id)
        fake.message_delay_seconds = 0

    presser = asyncio.ensure_future(press_stop())
    processed = await asyncio.wait_for(
        process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            redis_client=redis_client,
        ),
        timeout=10,
    )
    await presser

    assert processed == 1
    assert fake.interrupted is True
    assert task_library_prompt.last_run_status is LibraryPromptRunStatus.STOPPED
    assert request.status is ManualRequestStatus.DONE
    logs = await _node_logs_for(db_session, task.id)
    assert [log.status for log in logs] == [NodeLogStatus.STOPPED]
    assert not await is_manual_stop_requested(redis_client, task.id, request.id)


async def test_stop_button_interrupts_running_freeform_prompt(
    db_session: AsyncSession,
    tmp_path: Path,
    redis_client: Redis,
) -> None:
    task, user_id = await _make_task(db_session)
    request = await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text="долгий вопрос",
        requested_by=user_id,
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    fake.message_delay_seconds = 30

    async def press_stop() -> None:
        await asyncio.sleep(0.3)
        await request_manual_stop(redis_client, task.id, request.id)
        fake.message_delay_seconds = 0

    presser = asyncio.ensure_future(press_stop())
    await asyncio.wait_for(
        process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            redis_client=redis_client,
        ),
        timeout=10,
    )
    await presser

    logs = await _node_logs_for(db_session, task.id)
    assert [log.status for log in logs] == [NodeLogStatus.STOPPED]


class TestQueueAfterTaskStop:
    async def test_keeps_rest_queued(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
    ) -> None:
        """
        «Остановить» задачу не должно отправлять агенту каждый оставшийся
        запрос только затем, чтобы тут же его прервать.
        """
        task, user_id = await _make_task(db_session)
        requests = [
            await enqueue_freeform_prompt_run(
                db_session,
                task_id=task.id,
                raw_prompt_text=f"q{index}",
                requested_by=user_id,
            )
            for index in range(3)
        ]
        await request_task_control(redis_client, task.id, TaskControlCommand.STOP)
        fake = FakeClaudeAgentClient(messages_per_query=_results_for(3))

        processed = await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            redis_client=redis_client,
        )

        assert processed == 0
        assert fake.queries == []
        assert fake.interrupted is False
        assert [request.status for request in requests] == [ManualRequestStatus.QUEUED] * 3
        assert await _node_logs_for(db_session, task.id) == []


def _results_for(count: int) -> list[list[Message]]:
    return [[make_result_message()] for _ in range(count)]


class TestFreeformRendering:
    @pytest.mark.parametrize(
        ("raw_text", "expected"),
        [
            ("Задача {{task.code}}: {{task.title}}", "Задача {code}: t"),
            ("/review {{task.code}}", "/review {{{{task.code}}}}"),
        ],
        ids=["variables", "slash_command"],
    )
    async def test_sent_text(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
        raw_text: str,
        expected: str,
    ) -> None:
        task, user_id = await _make_task(db_session)
        await enqueue_freeform_prompt_run(
            db_session,
            task_id=task.id,
            raw_prompt_text=raw_text,
            requested_by=user_id,
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])

        await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            redis_client=redis_client,
        )

        sent = expected.format(code=task.code)
        assert fake.queries == [sent]
        logs = await _node_logs_for(db_session, task.id)
        assert logs[0].rendered_prompt == sent


class TestLibraryPromptTimeout:
    async def test_fails_once_without_retry(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
    ) -> None:
        """
        Раздел 21.2, сценарий 9: превышение `timeout_seconds` запуска из
        библиотеки — `failed` без повторной попытки; задача не падает.
        """
        task, task_library_prompt, request = await _enqueue_library_run(db_session)
        node = await db_session.get(Node, task_library_prompt.node_id)
        assert node is not None
        await set_execution_settings(db_session, timeout_seconds=1)
        node.max_retries = 3
        await db_session.flush()

        class HangingClient(FakeClaudeAgentClient):
            async def interrupt(self) -> None:
                self.message_delay_seconds = 0
                await super().interrupt()

        fake = HangingClient(messages_per_query=[[make_result_message()]])
        fake.message_delay_seconds = 30

        await asyncio.wait_for(
            process_manual_queue_once(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                redis_client=redis_client,
            ),
            timeout=20,
        )

        logs = await _node_logs_for(db_session, task.id)
        assert [(log.status, log.attempt_number) for log in logs] == [(NodeLogStatus.FAILED, 1)]
        assert fake.queries == [_LIBRARY_PROMPT_TEXT]
        assert fake.interrupted is True
        assert task_library_prompt.last_run_status is LibraryPromptRunStatus.FAILED
        assert request.status is ManualRequestStatus.DONE
        await db_session.refresh(task)
        assert task.status is TaskStatus.IN_PROGRESS


class _AlwaysWaitGate:
    """Ворота: все аккаунты на пороге; запоминают тип хода."""

    def __init__(self) -> None:
        self.asked: list[NodeType | None] = []

    async def __call__(self, *, node_type: NodeType | None = None) -> datetime | None:
        self.asked.append(node_type)
        return datetime.now(UTC) + timedelta(hours=1)


async def _queued_request(
    db_session: AsyncSession,
    task: Task,
    user_id: uuid.UUID,
    node_type: NodeType | None,
) -> TaskManualRequestQueue:
    """Свободный промт (``node_type`` None) или запуск ноды библиотеки."""
    node = None
    if node_type is not None:
        node = await _make_library_node(db_session, created_by=user_id, node_type=node_type)
        node.script_language = ScriptLanguage.PYTHON
        node.script_content = "print('ok')"
    request = TaskManualRequestQueue(
        task_id=task.id,
        request_type=(
            ManualRequestType.FREEFORM_PROMPT if node is None else ManualRequestType.LIBRARY_PROMPT
        ),
        node_id=None if node is None else node.id,
        raw_prompt_text="вопрос" if node is None else None,
        requested_by=user_id,
        status=ManualRequestStatus.QUEUED,
        requested_at=datetime.now(UTC),
    )
    db_session.add(request)
    await db_session.flush()
    return request


class TestLimitGateByRequest:
    """Раздел 19.7: ворота лимита ручной очереди — только перед ходом модели."""

    async def _process(
        self,
        db_session: AsyncSession,
        task: Task,
        *,
        tmp_path: Path,
        redis_client: Redis,
        gate: _AlwaysWaitGate,
    ) -> int:
        return await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[])),
            repos_path=tmp_path,
            redis_client=redis_client,
            limit_gate=gate,
        )

    @pytest.mark.parametrize(
        "node_type",
        [None, NodeType.PLAIN_PROMPT],
        ids=["freeform", "library_prompt"],
    )
    async def test_model_request_waits(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
        node_type: NodeType | None,
    ) -> None:
        task, user_id = await _make_task(db_session)
        request = await _queued_request(db_session, task, user_id, node_type)
        gate = _AlwaysWaitGate()

        with pytest.raises(LlmLimitWaitError):
            await self._process(
                db_session,
                task,
                tmp_path=tmp_path,
                redis_client=redis_client,
                gate=gate,
            )

        await db_session.refresh(request)
        assert (request.status, gate.asked) == (ManualRequestStatus.QUEUED, [NodeType.PLAIN_PROMPT])

    async def test_library_script_not_gated(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
    ) -> None:
        task, user_id = await _make_task(db_session)
        request = await _queued_request(db_session, task, user_id, NodeType.SCRIPT)
        gate = _AlwaysWaitGate()

        processed = await self._process(
            db_session,
            task,
            tmp_path=tmp_path,
            redis_client=redis_client,
            gate=gate,
        )

        await db_session.refresh(request)
        assert (processed, request.status, gate.asked) == (1, ManualRequestStatus.DONE, [])


class TestManualPromptStatus:
    @pytest.mark.parametrize("library", [False, True])
    @pytest.mark.parametrize("success", [False, True])
    async def test_prompt_returns_to_pause(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        library: bool,
        success: bool,
    ) -> None:
        task, user_id = await _make_task(db_session)
        task.status = TaskStatus.PAUSED
        await db_session.commit()
        if library:
            node = await _make_library_node(db_session, created_by=user_id)
            link = TaskLibraryPrompt(task_id=task.id, node_id=node.id, added_by=user_id)
            db_session.add(link)
            await db_session.flush()
            await enqueue_library_prompt_run(
                db_session,
                task_library_prompt=link,
                node=node,
                requested_by=user_id,
            )
        else:
            await enqueue_freeform_prompt_run(
                db_session,
                task_id=task.id,
                raw_prompt_text="Проверь код",
                requested_by=user_id,
            )
        fake = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message(is_error=not success)]]
        )
        original_query = fake.query
        seen: list[TaskStatus] = []

        async def query(prompt: str) -> None:
            await db_session.refresh(task)
            seen.append(task.status)
            await original_query(prompt)

        monkeypatch.setattr(fake, "query", query)
        processed = await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            redis_client=redis_client,
        )
        assert processed == 1
        assert seen == [TaskStatus.IN_PROGRESS]
        await db_session.refresh(task)
        assert task.status is TaskStatus.PAUSED
        logs = await _node_logs_for(db_session, task.id)
        assert logs[-1].status is (NodeLogStatus.SUCCESS if success else NodeLogStatus.FAILED)

    @pytest.mark.parametrize("changed_status", [TaskStatus.DONE, TaskStatus.FAILED])
    async def test_final_status_wins(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        changed_status: TaskStatus,
    ) -> None:
        task, user_id = await _make_task(db_session)
        task.status = TaskStatus.PAUSED
        await db_session.commit()
        await enqueue_freeform_prompt_run(
            db_session,
            task_id=task.id,
            raw_prompt_text="Проверь код",
            requested_by=user_id,
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        original_query = fake.query

        async def query(prompt: str) -> None:
            await db_session.execute(
                sa.update(Task).where(Task.id == task.id).values(status=changed_status)
            )
            await db_session.commit()
            await original_query(prompt)

        monkeypatch.setattr(fake, "query", query)
        assert (
            await process_manual_queue_once(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                redis_client=redis_client,
            )
            == 1
        )
        await db_session.refresh(task)
        assert task.status is changed_status
