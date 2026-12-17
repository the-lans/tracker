"""Тесты `tasks/session_worker.py` — полный прогон задачи одним таском сессии.

Реальный `ClaudeSDKClient` подменён `FakeClaudeAgentClient`, собственные
сессии БД и Redis воркера — тестовыми (в общей откатываемой транзакции).
Origin репозитория — локальный bare-репозиторий, как в `test_git_ops.py`.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy as sa
import structlog
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    PermissionResultAllow,
    ProcessError,
    TextBlock,
)
from claude_agent_sdk.types import ToolPermissionContext
from sqlalchemy.ext.asyncio import AsyncSession

from clients.claude_agent import COMPACT_COMMAND, REMOTE_CONTROL_EXTRA_ARG
from db.models.enums import (
    LlmAccountStatus,
    LlmSwitchReason,
    ManualRequestStatus,
    ManualRequestType,
    McpAuthType,
    McpIsolationMode,
    MergeStatus,
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    RemoteControlStatus,
    RepositoryRole,
    ScriptLanguage,
    TaskStatus,
)
from db.models.llm import LlmAccount
from db.models.logs import NodeLog
from db.models.mcp import McpServer
from db.models.pipelines import Node, TaskNode
from db.models.prompts import TaskManualRequestQueue
from db.models.repositories import Repository, Template, TemplateMcpServer
from db.models.tasks import Task, TaskRepository
from db.models.users import User
from db.queries.session_events import list_session_events
from prompts.agent import (
    PLAN_ACCEPTED_MESSAGE,
    PLAN_REVISE_DENIED,
)
from services import gitlab_sync, pipeline_orchestrator
from services import task_status as task_status_module
from services.account_router import TaskAccountRouter
from services.claude_config import DEFAULT_HISTORY_RETENTION_DAYS
from services.crypto import encrypt
from services.failure_continuation import pause_after_failure
from services.go_cache import GO_CACHE_LIMIT_BYTES
from services.llm_routing import resolve_session_token
from services.maintenance import MAINTENANCE_KEY, RECOVERY_KEY
from services.manual_admission import close_manual_requests
from services.manual_queue import enqueue_freeform_prompt_run
from services.notifications import NotificationEvent
from services.plan_execution import implementation_prompt
from services.plan_mode import (
    PlanDecisionOption,
    encode_decision,
)
from services.prompt_injection import (
    InjectionAction,
    InjectionReply,
    PromptInjector,
    send_injection_command,
)
from services.session_context import clear_task_session_context
from services.session_heartbeat import is_session_alive
from services.session_recovery_metrics import read_recovery_metrics
from services.system_settings import get_system_settings
from services.task_control import (
    TaskControlCommand,
    consume_bridge_reconnect,
    consume_task_control,
    read_task_control,
    request_bridge_reconnect,
    request_task_control,
)
from services.task_nodes import CustomNodeDraft, add_custom_task_node
from services.task_status import transition_task_status
from services.task_workspace import build_branch_name
from tasks import session_worker
from tests.factories import (
    make_llm_account,
    make_pipeline,
    make_repository,
    make_task,
    make_user,
    set_execution_settings,
)
from tests.fakes import (
    FakeClaudeAgentClient,
    make_assistant_error,
    make_rate_limit_event,
    make_result_message,
    patch_plan_mode_signals,
)
from tests.worker_support import (
    GIT_AUTHOR_ARGS,
    WorkerEnv,
    assert_cli_in_session_container,
    init_bare_origin,
    run_command,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from claude_agent_sdk import Message
    from redis.asyncio import Redis

_REPOSITORY_NAME = "backend"
_LIMIT_RESET = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)


async def _make_task(
    db_session: AsyncSession,
    *,
    status: TaskStatus,
    origin: Path | None = None,
    with_llm_account: bool = True,
    bridge: RemoteControlStatus = RemoteControlStatus.UNAVAILABLE,
) -> Task:
    user = await make_user(db_session)
    pipeline = await make_pipeline(db_session, created_by=user.id)
    llm_account_id = None
    if with_llm_account:
        llm_account_id = (await make_llm_account(db_session, owner_id=user.id)).id
    task = await make_task(
        db_session,
        created_by=user.id,
        pipeline_id=pipeline.id,
        status=status,
        llm_account_id=llm_account_id,
        remote_control_status=bridge,
    )
    if origin is not None:
        repository = await make_repository(
            db_session,
            name=_REPOSITORY_NAME,
            git_url=str(origin),
        )
        db_session.add(
            TaskRepository(
                task_id=task.id,
                repository_id=repository.id,
                role=RepositoryRole.READ_WRITE,
                branch_name=build_branch_name(task.code),
                base_branch="main",
            ),
        )
        await db_session.flush()
    return task


async def _add_node(
    db_session: AsyncSession,
    task: Task,
    *,
    order_index: int,
    node_type: NodeType = NodeType.PLAIN_PROMPT,
    pause_after: bool = False,
) -> Node:
    await set_execution_settings(db_session, max_retries=1)
    node = Node(
        created_by=task.created_by,
        pipeline_id=task.pipeline_id,
        order_index=order_index,
        name=f"node-{order_index}",
        node_type=node_type,
        prompt_template=f"шаг {order_index}" if node_type is NodeType.PLAIN_PROMPT else None,
        timeout_seconds=60,
        max_retries=1,
        retry_base_delay_seconds=0,
        is_skipped=False,
        is_library_item=False,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()
    db_session.add(
        TaskNode(
            task_id=task.id,
            node_id=node.id,
            order_index=order_index,
            pause_after=pause_after,
        ),
    )
    await db_session.flush()
    return node


def _results(count: int) -> list[list[Message]]:
    return [[make_result_message(session_id="sess-worker")] for _ in range(count)]


async def _run_worker(task: Task, **kwargs: Any) -> None:
    await session_worker._run_task_session_async(
        task.id,
        start_after_order_index=kwargs.get("start_after_order_index"),
        continuation=kwargs.get("continuation", False),
    )


async def test_completed_pipeline_pushes_work_branch_and_finishes_task(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
    tmp_path: Path,
) -> None:
    origin = init_bare_origin(tmp_path)
    task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
    await _add_node(db_session, task, order_index=0)
    repo_dir = worker_env.repos_root / task.code / _REPOSITORY_NAME

    async def agent_commits_work() -> None:
        (repo_dir / "feature.txt").write_text("результат\n")
        run_command("git", "add", "feature.txt", cwd=repo_dir)
        run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "работа агента", cwd=repo_dir)

    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(1),
        on_query=agent_commits_work,
    )

    await _run_worker(task)

    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE
    assert task.session_id == "sess-worker"
    branch = build_branch_name(task.code)
    assert "feature.txt" in run_command("git", "ls-tree", "--name-only", branch, cwd=origin)
    task_repository = (
        await db_session.execute(sa.select(TaskRepository).where(TaskRepository.task_id == task.id))
    ).scalar_one()
    assert task_repository.merge_status is MergeStatus.PUSHED


async def test_crash_during_session_fails_task_instead_of_hanging(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)
    await db_session.commit()

    async def sdk_crashes() -> None:
        raise RuntimeError("процесс claude упал")

    worker_env.client.connect = sdk_crashes  # type: ignore[method-assign]

    await _run_worker(task)

    await db_session.refresh(task)
    assert task.status is TaskStatus.FAILED
    assert task.last_failed_order_index == 0


async def test_worker_skips_task_already_claimed_by_another_worker(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
    await _add_node(db_session, task, order_index=0)

    await _run_worker(task)

    await db_session.refresh(task)
    assert task.status is TaskStatus.IN_PROGRESS
    assert worker_env.client.connected is False


@pytest.mark.parametrize("interrupt", [False, True])
async def test_clear_context_hands_session_over_to_continuation_task(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: bool,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1, node_type=NodeType.CLEAR_CONTEXT)
    await _add_node(db_session, task, order_index=2)
    worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

    if interrupt:
        original_clear = pipeline_orchestrator._clear_session_context

        async def clear_then_stop(*args: Any, **kwargs: Any) -> None:
            await original_clear(*args, **kwargs)
            await request_task_control(redis_client, task.id, TaskControlCommand.INTERRUPT)

        async def resume(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        monkeypatch.setattr(pipeline_orchestrator, "_clear_session_context", clear_then_stop)
        observed = _patch_pause_wait(monkeypatch, resume)

    await _run_worker(task)

    if interrupt:
        assert observed == [TaskStatus.PAUSED]

    assert worker_env.enqueued == [
        ([str(task.id)], {"start_after_order_index": 1, "continuation": True}),
    ]

    worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
    await _run_worker(task, start_after_order_index=1, continuation=True)

    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE
    assert worker_env.client.queries == ["шаг 2"]


async def _session_events(db_session: AsyncSession, task: Task) -> list[str]:
    events = await list_session_events(db_session, task.id)
    return [event.kind.value for event in events]


class TestSessionEvents:
    """Раздел 15.2: в ленте чата — сброс контекста и начало новой сессии."""

    @pytest.mark.parametrize(
        ("session_id", "expected"),
        [(None, ["session_started"]), ("sess-old", [])],
        ids=["new_session", "resumed_session"],
    )
    async def test_new_session_noted_once(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        session_id: str | None,
        expected: list[str],
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        task.session_id = session_id
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        assert await _session_events(db_session, task) == expected

    async def test_clear_context_node_noted_between_sessions(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1, node_type=NodeType.CLEAR_CONTEXT)
        await _add_node(db_session, task, order_index=2)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
        await _run_worker(task)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task, start_after_order_index=1, continuation=True)

        assert await _session_events(db_session, task) == [
            "session_started",
            "context_cleared",
            "session_started",
        ]


async def test_restart_after_failure_reruns_failed_node_only(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.FAILED)
    done_node = await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1)
    task.last_failed_order_index = 1
    db_session.add(
        NodeLog(
            task_id=task.id,
            node_id=done_node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.SUCCESS,
        ),
    )
    await db_session.flush()
    worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

    await _run_worker(task, start_after_order_index=0)

    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE
    assert worker_env.client.queries == ["шаг 1"]


async def _enqueue_freeform(db_session: AsyncSession, task: Task, text: str) -> None:
    await enqueue_freeform_prompt_run(
        db_session,
        task_id=task.id,
        raw_prompt_text=text,
        requested_by=task.created_by,
    )


async def test_manual_request_runs_before_next_pipeline_node(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
) -> None:
    """Раздел 7.3: очередь FIFO обрабатывается «прежде, чем переходить к
    следующей ноде пайплайна»."""
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1)

    async def user_sends_prompts_during_first_node() -> None:
        if len(worker_env.client.queries) == 1:
            await _enqueue_freeform(db_session, task, "первый вопрос")
            await _enqueue_freeform(db_session, task, "второй вопрос")

    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(4),
        on_query=user_sends_prompts_during_first_node,
    )

    await _run_worker(task)

    assert worker_env.client.queries == ["шаг 0", "первый вопрос", "второй вопрос", "шаг 1"]
    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE


async def test_manual_request_queued_during_last_node_runs_before_done(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)

    async def user_sends_prompt() -> None:
        if len(worker_env.client.queries) == 1:
            await _enqueue_freeform(db_session, task, "вопрос напоследок")

    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(2),
        on_query=user_sends_prompt,
    )

    await _run_worker(task)

    assert worker_env.client.queries == ["шаг 0", "вопрос напоследок"]
    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE


def _patch_pause_wait(
    monkeypatch: pytest.MonkeyPatch,
    on_wait: Any,
) -> list[TaskStatus]:
    """Пока воркер стоит на паузе, он ждёт сигнала и не трогает БД — здесь
    и выполняются действия «пользователя»."""
    observed: list[TaskStatus] = []

    async def fake_wait(_redis: Any, _task_id: uuid.UUID, *, timeout: float | None) -> bool:
        await on_wait(observed)
        return True

    monkeypatch.setattr(session_worker, "wait_for_task_signal", fake_wait)
    return observed


async def test_pause_holds_session_runs_manual_prompts_and_resumes(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1)

    async def user_presses_pause() -> None:
        if len(worker_env.client.queries) == 1:
            await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)

    async def while_paused(observed: list[TaskStatus]) -> None:
        await db_session.refresh(task)
        observed.append(task.status)
        await _enqueue_freeform(db_session, task, "вопрос на паузе")
        await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

    observed = _patch_pause_wait(monkeypatch, while_paused)
    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(3),
        on_query=user_presses_pause,
    )

    await _run_worker(task)

    assert observed == [TaskStatus.PAUSED]
    assert worker_env.client.queries == ["шаг 0", "вопрос на паузе", "шаг 1"]
    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE
    assert await read_task_control(redis_client, task.id) is None


async def test_stop_while_paused_completes_task(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1)

    async def user_presses_pause() -> None:
        await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)

    async def while_paused(_observed: list[TaskStatus]) -> None:
        await request_task_control(redis_client, task.id, TaskControlCommand.STOP)

    _patch_pause_wait(monkeypatch, while_paused)
    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(1),
        on_query=user_presses_pause,
    )

    await _run_worker(task)

    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE
    assert task.last_failed_order_index is None
    assert worker_env.client.queries == ["шаг 0"]


class TestInterruptedTurnRecovery:
    async def test_requires_resume_before_retry(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
        node = await _add_node(db_session, task, order_index=0)
        log = NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.RUNNING,
        )
        db_session.add(log)
        await db_session.commit()

        async def stop_container(_task_id: uuid.UUID, *, task_code: str | None = None) -> None:
            pass

        async def resume(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert worker_env.client.queries == []
            assert log.status is NodeLogStatus.STOPPED
            assert "Результат действий неизвестен" in (log.error_message or "")
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        monkeypatch.setattr(session_worker, "stop_task_session_containers", stop_container)
        observed = _patch_pause_wait(monkeypatch, resume)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
        await session_worker._restore_paused_task(task.id)

        assert observed == [TaskStatus.PAUSED]
        assert worker_env.client.queries == ["шаг 0"]
        assert task.status is TaskStatus.DONE


class TestQuestionRecovery:
    @pytest.mark.parametrize("restart_after_answer", [False, True])
    async def test_restores_question_and_waits_before_replay(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        restart_after_answer: bool,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.AWAITING_INPUT)
        node = await _add_node(db_session, task, order_index=0)
        log = NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.AWAITING_DECISION,
            pending_question="Какой кеш?",
            decision_checkpoint={
                "questionnaire": {
                    "questions": [
                        {"question": "Какая база?"},
                        {"question": "Какой кеш?", "options": [{"label": "Redis"}]},
                    ],
                    "index": 1,
                    "answers": {"Какая база?": "PostgreSQL"},
                }
            },
        )
        db_session.add(log)
        await db_session.commit()

        async def stop_container(_task_id: uuid.UUID) -> None:
            pass

        async def answer_or_resume(_redis: Redis, _task_id: uuid.UUID, *, timeout: float) -> bool:
            assert worker_env.client.queries == []
            if task.status is TaskStatus.AWAITING_INPUT:
                assert log.pending_question == "Какой кеш?"
                log.user_input_text = "0"
                await db_session.commit()
            else:
                assert task.status is TaskStatus.PAUSED
                await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)
            return True

        monkeypatch.setattr(session_worker, "stop_task_session_containers", stop_container)
        monkeypatch.setattr(session_worker, "wait_for_task_signal", answer_or_resume)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        if restart_after_answer:

            async def interrupted(*args: object, **kwargs: object) -> None:
                raise RuntimeError("restart")

            with monkeypatch.context() as patch:
                patch.setattr(session_worker, "_run_owned_session", interrupted)
                with pytest.raises(RuntimeError, match="restart"):
                    await session_worker._restore_paused_task(task.id)

        await session_worker._restore_paused_task(task.id)

        assert task.status is TaskStatus.DONE
        [prompt] = worker_env.client.queries
        assert "Какая база?: PostgreSQL" in prompt
        assert "Какой кеш?: Redis" in prompt


class TestPlanReviewRecovery:
    @pytest.mark.parametrize("revise", [False, True])
    async def test_restores_plan_decision(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        revise: bool,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.PLAN_REVIEW)
        task.session_id = "sess-worker"
        task.auto_accept_plan = revise
        node = await _add_node(db_session, task, order_index=0, node_type=NodeType.PLAN_PROMPT)
        node.prompt_template = "Составь план"
        await _add_node(db_session, task, order_index=1)
        log = NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.AWAITING_DECISION,
            pending_plan_text="Сохранённый план",
        )
        db_session.add(log)
        await db_session.commit()

        async def stop_container(_task_id: uuid.UUID) -> None:
            pass

        async def accept(_redis: Redis, _task_id: uuid.UUID, *, timeout: float) -> bool:
            assert log.pending_plan_text == "Сохранённый план"
            assert task.status is TaskStatus.PLAN_REVIEW
            log.user_input_text = (
                encode_decision(PlanDecisionOption.REVISE, feedback_text="Добавь тесты")
                if revise
                else PlanDecisionOption.ACCEPT_AUTO
            )
            await db_session.commit()
            return True

        monkeypatch.setattr(session_worker, "stop_task_session_containers", stop_container)
        monkeypatch.setattr(session_worker, "wait_for_task_signal", accept)

        async def submit_revised_plan() -> None:
            if revise and len(worker_env.client.queries) == 1:
                callback = worker_env.options[0].can_use_tool
                assert callback is not None
                await callback("ExitPlanMode", {"plan": "Уточнённый план"}, ToolPermissionContext())

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(3 if revise else 2),
            on_query=submit_revised_plan,
        )
        await session_worker._restore_paused_task(task.id)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert log.status is (NodeLogStatus.STOPPED if revise else NodeLogStatus.RUNNING)
        assert worker_env.options[0].resume == "sess-worker"
        assert worker_env.client.queries[-1] == "шаг 1"
        if revise:
            assert "Сохранённый план" in worker_env.client.queries[0]
            assert "Добавь тесты" in worker_env.client.queries[0]
        else:
            assert worker_env.client.queries == [implementation_prompt("Сохранённый план"), "шаг 1"]


class TestPausedSessionRecovery:
    @pytest.mark.parametrize("initial_status", [TaskStatus.PAUSED, TaskStatus.IN_PROGRESS])
    async def test_restores_idle_pause(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        initial_status: TaskStatus,
    ) -> None:
        task = await _make_task(db_session, status=initial_status)
        task.session_id = "sess-worker"
        first_node = await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        db_session.add(
            NodeLog(
                task_id=task.id,
                node_id=first_node.id,
                trigger_type=NodeLogTriggerType.PIPELINE,
                status=NodeLogStatus.SUCCESS,
            )
        )
        await db_session.commit()

        await redis_client.hset(RECOVERY_KEY, mapping={"_manifest": "1", str(task.id): "pending"})
        stopped: list[uuid.UUID] = []

        async def stop_previous_container(task_id: uuid.UUID) -> None:
            stopped.append(task_id)

        async def resume(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert await redis_client.hget(RECOVERY_KEY, str(task.id)) == b"ready"
            assert worker_env.client.queries == []
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        monkeypatch.setattr(session_worker, "stop_task_session_containers", stop_previous_container)
        observed = _patch_pause_wait(monkeypatch, resume)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        with structlog.testing.capture_logs() as logs:
            await session_worker._restore_paused_task(task.id)

        results = [event for event in logs if event["event"] == "paused_session_recovery_result"]
        assert [event["outcome"] for event in results] == ["ready"]
        assert results[0]["duration_ms"] >= 0
        metrics = await read_recovery_metrics(redis_client)
        assert metrics.attempts["ready"] == 1
        assert sum(metrics.ready_bucket_counts) == 1

        await db_session.refresh(task)
        assert stopped == [task.id]
        assert worker_env.options[0].resume == "sess-worker"
        assert observed == [TaskStatus.PAUSED]
        assert task.status is TaskStatus.DONE
        assert worker_env.client.queries == ["шаг 1"]

    async def test_docker_timeout_leaves_pause_for_retry(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.PAUSED)
        await db_session.flush()

        async def docker_times_out(_task_id: uuid.UUID) -> None:
            raise TimeoutError

        monkeypatch.setattr(session_worker, "stop_task_session_containers", docker_times_out)
        with structlog.testing.capture_logs() as logs:
            await session_worker._restore_paused_task(task.id)

        await db_session.refresh(task)
        assert task.status is TaskStatus.PAUSED
        metrics = await read_recovery_metrics(redis_client)
        assert metrics.attempts["docker_timeout"] == 1
        assert sum(metrics.ready_bucket_counts) == 0
        assert not await is_session_alive(redis_client, task.id)
        assert [
            event["outcome"] for event in logs if event["event"] == "paused_session_recovery_result"
        ] == ["docker_timeout"]


class TestGoCache:
    """Кеши Go в каталоге задачи: порог между нодами и удаление при `done`."""

    async def _run_paused_then_stopped(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        *,
        tmp_path: Path,
        on_pause: Callable[[Path], None] = lambda _directory: None,
    ) -> Path:
        """Две ноды: пауза после первой, затем остановка. Возвращает каталог сессии задачи."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        session_dir = tmp_path / "sessions" / task.code
        (session_dir / "go-cache").mkdir(parents=True)
        (session_dir / "go-mod").mkdir()
        # Разрежённый файл: размер больше порога, места на диске он не занимает.
        with (session_dir / "go-cache" / "entry").open("wb") as entry:
            entry.truncate(GO_CACHE_LIMIT_BYTES + 1)

        async def user_presses_pause() -> None:
            await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)

        async def while_paused(_observed: list[TaskStatus]) -> None:
            on_pause(session_dir)
            await request_task_control(redis_client, task.id, TaskControlCommand.STOP)

        _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            on_query=user_presses_pause,
        )
        await _run_worker(task)
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        return session_dir

    async def test_oversized_cache_trimmed_between_nodes(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        seen: dict[str, bool] = {}

        def record(session_dir: Path) -> None:
            seen["build"] = (session_dir / "go-cache").exists()
            seen["modules"] = (session_dir / "go-mod").exists()

        await self._run_paused_then_stopped(
            db_session,
            worker_env,
            redis_client,
            monkeypatch,
            tmp_path=tmp_path,
            on_pause=record,
        )

        assert seen == {"build": False, "modules": True}

    async def test_done_removes_caches(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        session_dir = await self._run_paused_then_stopped(
            db_session,
            worker_env,
            redis_client,
            monkeypatch,
            tmp_path=tmp_path,
        )

        assert not (session_dir / "go-cache").exists()
        assert not (session_dir / "go-mod").exists()


async def test_stop_during_node_interrupts_session_and_completes_task(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
    redis_client: Redis,
) -> None:
    task = await _make_task(db_session, status=TaskStatus.QUEUED)
    await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1)
    pending: list[asyncio.Future[None]] = []

    async def press_stop_soon() -> None:
        await asyncio.sleep(0.3)
        await request_task_control(redis_client, task.id, TaskControlCommand.STOP)
        worker_env.client.message_delay_seconds = 0

    async def long_running_node() -> None:
        worker_env.client.message_delay_seconds = 30
        pending.append(asyncio.ensure_future(press_stop_soon()))

    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(1),
        on_query=long_running_node,
    )

    await asyncio.wait_for(_run_worker(task), timeout=15)
    await asyncio.gather(*pending)

    await db_session.refresh(task)
    assert task.status is TaskStatus.DONE
    assert task.last_failed_order_index is None
    assert worker_env.client.interrupted is True
    statuses = (
        (await db_session.execute(sa.select(NodeLog.status).where(NodeLog.task_id == task.id)))
        .scalars()
        .all()
    )
    assert statuses == [NodeLogStatus.STOPPED]


class TestStopFinalization:
    async def test_stop_before_finalization_skips_push(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        original = close_manual_requests
        pushed = False

        async def stop_before_close(session: AsyncSession, task_id: uuid.UUID) -> None:
            await request_task_control(redis_client, task_id, TaskControlCommand.STOP)
            await original(session, task_id)

        async def record_push(*_args: Any, **_kwargs: Any) -> None:
            nonlocal pushed
            pushed = True

        monkeypatch.setattr(session_worker, "close_manual_requests", stop_before_close)
        monkeypatch.setattr(session_worker, "push_task_workspace", record_push)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
        await _run_worker(task)
        await db_session.refresh(task)

        assert task.status is TaskStatus.DONE
        assert pushed is False


def _push_conflicting_base_update(tmp_path: Path, origin: Path) -> None:
    updater_dir = tmp_path / "updater"
    run_command("git", "clone", str(origin), str(updater_dir), cwd=tmp_path)
    (updater_dir / "README.md").write_text("изменение родительской задачи\n")
    run_command("git", "add", "README.md", cwd=updater_dir)
    run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "смерджен родитель", cwd=updater_dir)
    run_command("git", "push", "origin", "main", cwd=updater_dir)


@pytest.mark.parametrize("agent_resolves", [True, False])
async def test_rebase_conflict_is_resolved_by_agent_before_next_node(
    db_session: AsyncSession,
    worker_env: WorkerEnv,
    tmp_path: Path,
    agent_resolves: bool,
) -> None:
    """Раздел 14.1: `rebase_conflict -> in_progress (после автообработки)`,
    иначе `-> failed`."""
    origin = init_bare_origin(tmp_path)
    task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
    await _add_node(db_session, task, order_index=0)
    await _add_node(db_session, task, order_index=1)
    repo_dir = worker_env.repos_root / task.code / _REPOSITORY_NAME

    async def agent_and_periodic_task() -> None:
        call = len(worker_env.client.queries)
        if call == 1:
            # Нода 0: агент коммитит, а тем временем родителя смерджили и
            # периодическая задача поймала конфликт ребейза.
            (repo_dir / "README.md").write_text("изменение дочерней задачи\n")
            run_command("git", "add", "README.md", cwd=repo_dir)
            run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "работа агента", cwd=repo_dir)
            _push_conflicting_base_update(tmp_path, origin)
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.REBASE_CONFLICT,
            )
        elif call == 2 and agent_resolves:
            run_command("git", "fetch", "origin", "main", cwd=repo_dir)
            subprocess.run(
                ["git", *GIT_AUTHOR_ARGS, "rebase", "origin/main"],
                cwd=repo_dir,
                capture_output=True,
                check=False,
            )
            (repo_dir / "README.md").write_text("обе правки объединены\n")
            run_command("git", "add", "README.md", cwd=repo_dir)
            run_command(
                "git",
                *GIT_AUTHOR_ARGS,
                "-c",
                "core.editor=true",
                "rebase",
                "--continue",
                cwd=repo_dir,
            )

    worker_env.client = FakeClaudeAgentClient(
        messages_per_query=_results(3),
        on_query=agent_and_periodic_task,
    )

    await _run_worker(task)

    await db_session.refresh(task)
    if agent_resolves:
        assert task.status is TaskStatus.DONE
        assert worker_env.client.queries[2] == "шаг 1"
        branch = build_branch_name(task.code)
        tree = run_command("git", "show", f"{branch}:README.md", cwd=origin)
        assert tree == "обе правки объединены\n"
    else:
        assert task.status is TaskStatus.FAILED
        assert task.last_failed_order_index == 1
        assert len(worker_env.client.queries) == 2


async def _refreshed_status(db_session: AsyncSession, task: Task) -> TaskStatus:
    await db_session.refresh(task)
    return task.status


class TestTaskLogContext:
    async def test_events_carry_task_id(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """
        Раздел 17.2: события общих сервисов (сессия, оркестратор) пишутся с
        `task_id` задачи, которую обрабатывает воркер.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        merge_context = [structlog.contextvars.merge_contextvars]
        with structlog.testing.capture_logs(processors=merge_context) as logs:
            await _run_worker(task)

        events = {entry["event"]: entry.get("task_id") for entry in logs}
        for event in ("session_connected", "session_query_started", "node_succeeded"):
            assert events[event] == str(task.id)


class TestConflictAfterRestart:
    async def test_resolved_before_nodes(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
    ) -> None:
        """
        После неудачной автообработки и «Перезапустить» статус уже не
        `rebase_conflict`, но ветка не перебазирована — её нельзя пушить как есть.
        """
        origin = init_bare_origin(tmp_path)
        task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        repo_dir = worker_env.repos_root / task.code / _REPOSITORY_NAME

        async def conflict_appears_and_agent_gives_up() -> None:
            if len(worker_env.client.queries) != 1:
                return
            (repo_dir / "README.md").write_text("изменение дочерней задачи\n")
            run_command("git", "add", "README.md", cwd=repo_dir)
            run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "работа агента", cwd=repo_dir)
            _push_conflicting_base_update(tmp_path, origin)
            # Как `gitlab_sync.rebase_child_task_repositories_on_parent_merge`.
            await db_session.execute(
                sa.update(TaskRepository)
                .where(TaskRepository.task_id == task.id)
                .values(merge_status=MergeStatus.CONFLICT),
            )
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.REBASE_CONFLICT,
            )

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=conflict_appears_and_agent_gives_up,
        )
        await _run_worker(task)
        assert await _refreshed_status(db_session, task) is TaskStatus.FAILED
        assert task.last_failed_order_index == 1

        async def agent_resolves_on_first_query() -> None:
            if len(worker_env.client.queries) != 1:
                return
            run_command("git", "fetch", "origin", "main", cwd=repo_dir)
            subprocess.run(
                ["git", *GIT_AUTHOR_ARGS, "rebase", "origin/main"],
                cwd=repo_dir,
                capture_output=True,
                check=False,
            )
            (repo_dir / "README.md").write_text("обе правки объединены\n")
            run_command("git", "add", "README.md", cwd=repo_dir)
            run_command(
                "git",
                *GIT_AUTHOR_ARGS,
                "-c",
                "core.editor=true",
                "rebase",
                "--continue",
                cwd=repo_dir,
            )

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=agent_resolves_on_first_query,
        )
        await _run_worker(task, start_after_order_index=0)

        assert await _refreshed_status(db_session, task) is TaskStatus.DONE
        assert "rebase" in worker_env.client.queries[0]
        assert worker_env.client.queries[1] == "шаг 1"
        branch = build_branch_name(task.code)
        merged = run_command("git", "show", f"{branch}:README.md", cwd=origin)
        assert merged == "обе правки объединены\n"


class TestChildRebaseOnParentMerge:
    """
    Раздел 21.2, сценарий 10: ветку родителя слили — периодическая задача
    в своей сессии БД отмечает ребейз, воркер дочерней задачи выполняет его
    перед следующей нодой, и ветка уходит в origin уже на новой базе.
    """

    async def test_worker_rebases_before_next_node(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        worker_env: WorkerEnv,
        tmp_path: Path,
    ) -> None:
        origin = init_bare_origin(tmp_path)
        parent_dir = tmp_path / "parent"
        run_command("git", "clone", str(origin), str(parent_dir), cwd=tmp_path)
        run_command("git", "checkout", "-b", "feature/RR-parent", cwd=parent_dir)
        (parent_dir / "parent.txt").write_text("работа родителя\n")
        run_command("git", "add", "parent.txt", cwd=parent_dir)
        run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "работа родителя", cwd=parent_dir)
        run_command("git", "push", "origin", "feature/RR-parent", cwd=parent_dir)

        task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
        [child_repository] = (
            await db_session.execute(
                sa.select(TaskRepository).where(TaskRepository.task_id == task.id),
            )
        ).scalars()
        child_repository.base_branch = "feature/RR-parent"
        parent = await make_task(db_session, created_by=task.created_by, status=TaskStatus.DONE)
        task.parent_task_id = parent.id
        parent_repository = TaskRepository(
            task_id=parent.id,
            repository_id=child_repository.repository_id,
            role=RepositoryRole.READ_WRITE,
            branch_name="feature/RR-parent",
            base_branch="main",
            merge_status=MergeStatus.MERGED,
        )
        db_session.add(parent_repository)
        await db_session.flush()
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        repo_dir = worker_env.repos_root / task.code / _REPOSITORY_NAME

        async def parent_merged_during_first_node() -> None:
            if len(worker_env.client.queries) != 1:
                return
            (repo_dir / "child.txt").write_text("работа дочерней задачи\n")
            run_command("git", "add", "child.txt", cwd=repo_dir)
            run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "работа агента", cwd=repo_dir)
            # Слияние ветки родителя в main и ещё один коммит в main после него.
            run_command("git", "checkout", "-B", "main", "origin/main", cwd=parent_dir)
            run_command("git", "merge", "--ff-only", "feature/RR-parent", cwd=parent_dir)
            (parent_dir / "after_merge.txt").write_text("после слияния\n")
            run_command("git", "add", "after_merge.txt", cwd=parent_dir)
            run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "после слияния", cwd=parent_dir)
            run_command("git", "push", "origin", "main", cwd=parent_dir)
            await _run_periodic_rebase_request(db_session, redis_client)

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=parent_merged_during_first_node,
        )

        await _run_worker(task)

        assert await _refreshed_status(db_session, task) is TaskStatus.DONE
        # Чистый ребейз агенту не поручается.
        assert worker_env.client.queries == ["шаг 0", "шаг 1"]
        await db_session.refresh(child_repository)
        assert child_repository.base_branch == "main"
        assert child_repository.rebase_requested_at is None
        branch = build_branch_name(task.code)
        pushed = run_command("git", "ls-tree", "--name-only", branch, cwd=origin).split()
        assert {"after_merge.txt", "child.txt", "parent.txt"} <= set(pushed)


async def _run_periodic_rebase_request(db_session: AsyncSession, redis_client: Redis) -> None:
    """
    Тело `rebase_child_branches_on_parent_merge` в отдельной сессии БД, как
    в процессе `worker`: объекты воркера сессии об отметке не знают.
    """
    periodic_session = AsyncSession(
        bind=db_session.bind,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    try:
        for parent_task_repository in await gitlab_sync.find_merged_parents_with_children(
            periodic_session,
        ):
            await gitlab_sync.request_child_rebases_on_parent_merge(
                periodic_session,
                parent_task_repository=parent_task_repository,
                redis_client=redis_client,
            )
    finally:
        await periodic_session.close()


class TestPauseRace:
    async def test_survives_concurrent_conflict(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Периодическая задача меняет статус параллельно с воркером: проигранный
        compare-and-swap паузы/продолжения не должен валить задачу в `failed`.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        raced: list[TaskStatus] = []

        async def periodic_task_marks_conflict(from_status: TaskStatus) -> None:
            raced.append(from_status)
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=from_status,
                to_status=TaskStatus.REBASE_CONFLICT,
            )

        real_consume = consume_task_control
        real_read = read_task_control

        async def racing_consume(
            redis: Any,
            task_id: uuid.UUID,
            command: TaskControlCommand,
        ) -> bool:
            if command is TaskControlCommand.PAUSE and not raced:
                await periodic_task_marks_conflict(TaskStatus.IN_PROGRESS)
            return await real_consume(redis, task_id, command)

        async def racing_read(redis: Any, task_id: uuid.UUID) -> TaskControlCommand | None:
            command = await real_read(redis, task_id)
            if command is TaskControlCommand.RESUME and len(raced) == 1:
                await periodic_task_marks_conflict(TaskStatus.PAUSED)
            return command

        monkeypatch.setattr(session_worker, "consume_task_control", racing_consume)
        monkeypatch.setattr(session_worker, "read_task_control", racing_read)

        async def user_presses_pause() -> None:
            if len(worker_env.client.queries) == 1:
                await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)

        async def while_paused(_observed: list[TaskStatus]) -> None:
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=user_presses_pause,
        )

        await _run_worker(task)

        assert raced == [TaskStatus.IN_PROGRESS, TaskStatus.PAUSED]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert worker_env.client.queries == ["шаг 0", "шаг 1"]


class TestQuestionDuringPausedPrompt:
    async def test_awaiting_input_then_back_to_paused(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Раздел 14.2, 14.3: ручной промт на паузе спрашивает пользователя —
        задача уходит в `awaiting_input` и возвращается на паузу.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        statuses_while_asking: list[TaskStatus] = []
        answers: list[str] = []
        offsets: list[int | None] = []

        async def user_answers(*, timeout: float | None) -> bool:
            await db_session.refresh(task)
            statuses_while_asking.append(task.status)
            pending = await db_session.scalar(
                sa.select(NodeLog).where(NodeLog.status == NodeLogStatus.AWAITING_DECISION),
            )
            assert pending is not None
            offsets.append(pending.decision_output_offset)
            pending.user_input_text = "0"
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, user_answers)

        async def agent_behaviour() -> None:
            if len(worker_env.client.queries) == 1:
                await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)
            if worker_env.client.queries[-1] == "вопрос на паузе":
                can_use_tool = worker_env.options[0].can_use_tool
                assert can_use_tool is not None
                question = {
                    "question": "Какую базу?",
                    "header": "База",
                    "options": [{"label": "main"}, {"label": "dev"}],
                    "multiSelect": False,
                }
                result = await can_use_tool(
                    "AskUserQuestion",
                    {"questions": [question]},
                    ToolPermissionContext(),
                )
                assert isinstance(result, PermissionResultAllow)
                assert result.updated_input is not None
                answers.append(result.updated_input["answers"]["Какую базу?"])

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            if len(observed) == 1:
                await _enqueue_freeform(db_session, task, "вопрос на паузе")
            else:
                await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(3),
            on_query=agent_behaviour,
        )

        await _run_worker(task)

        assert statuses_while_asking == [TaskStatus.AWAITING_INPUT]
        assert answers == ["main"]
        # Вопрос задан до текста ответа: решение — в начале ответа (раздел 15.2).
        assert offsets == [0]
        assert observed == [TaskStatus.PAUSED, TaskStatus.PAUSED]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE


# Мост, который трекер умеет поднимать (раздел 6.5), — не `unavailable`.
_BRIDGE_DOWN = RemoteControlStatus.DISCONNECTED


class TestBridgeReconnect:
    async def test_resumes_with_bridge(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
    ) -> None:
        """Раздел 6.5: «Переподключить» пересоздаёт процесс CLI между нодами."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED, bridge=_BRIDGE_DOWN)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)

        async def user_presses_reconnect() -> None:
            await request_bridge_reconnect(redis_client, task.id)

        first = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            on_query=user_presses_reconnect,
        )
        second = FakeClaudeAgentClient(messages_per_query=_results(1))
        worker_env.queued_clients = [first, second]

        await _run_worker(task)

        assert first.queries == ["шаг 0"]
        assert first.disconnected is True
        assert second.queries == ["шаг 1"]
        reconnect_options = worker_env.options[1]
        assert reconnect_options.resume == "sess-worker"
        assert REMOTE_CONTROL_EXTRA_ARG in reconnect_options.extra_args
        # Новый процесс CLI моста — снова в контейнере сессии (раздел 19.3).
        assert_cli_in_session_container(reconnect_options, task.id)
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert task.remote_control_status is RemoteControlStatus.CONNECTED

    async def test_before_first_turn(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
    ) -> None:
        """Мост поднят с первым процессом CLI, а `session_id` появится только с первым ходом."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED, bridge=_BRIDGE_DOWN)
        await _add_node(db_session, task, order_index=0)
        await request_bridge_reconnect(redis_client, task.id)
        first = FakeClaudeAgentClient(messages_per_query=[])
        second = FakeClaudeAgentClient(messages_per_query=_results(1))
        worker_env.queued_clients = [first, second]

        await _run_worker(task)

        assert first.queries == []
        assert second.queries == ["шаг 0"]
        reconnect_options = worker_env.options[1]
        assert reconnect_options.resume is None
        assert REMOTE_CONTROL_EXTRA_ARG in reconnect_options.extra_args
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert task.remote_control_status is RemoteControlStatus.CONNECTED

    async def test_last_node_request_dropped(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
    ) -> None:
        """
        Точки между нодами больше не будет — запрос снимается вместе с
        прогоном, статус не остаётся `reconnecting`.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED, bridge=_BRIDGE_DOWN)
        await _add_node(db_session, task, order_index=0)

        async def user_presses_reconnect() -> None:
            task.remote_control_status = RemoteControlStatus.RECONNECTING
            await db_session.commit()
            await request_bridge_reconnect(redis_client, task.id)

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            on_query=user_presses_reconnect,
        )

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert task.remote_control_status is RemoteControlStatus.DISCONNECTED
        assert await consume_bridge_reconnect(redis_client, task.id) is False
        assert len(worker_env.options) == 1

    async def test_unavailable_bridge_untouched(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
    ) -> None:
        """Раздел 6.3: мост недоступен — CLI без флага моста, запрос переподключения снимается."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)

        async def bridge_requested() -> None:
            await request_bridge_reconnect(redis_client, task.id)

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=bridge_requested,
        )

        await _run_worker(task)

        [options] = worker_env.options
        assert REMOTE_CONTROL_EXTRA_ARG not in options.extra_args
        await db_session.refresh(task)
        assert (task.status, task.remote_control_status) == (
            TaskStatus.DONE,
            RemoteControlStatus.UNAVAILABLE,
        )
        assert await consume_bridge_reconnect(redis_client, task.id) is False


class TestSessionContainer:
    async def test_cli_runs_in_session_container(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """
        Раздел 19.3: процесс CLI задачи — в контейнере сессии, не в контейнере воркера.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        [options] = worker_env.options
        assert_cli_in_session_container(options, task.id)
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE

    async def test_session_reaches_model_through_gateway(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        tmp_path: Path,
    ) -> None:
        """
        Разделы 6.4, 19.7: история — в директории сессии задачи, модель — через
        шлюз по токену, который действует, пока воркер держит сессию.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        resolved: list[uuid.UUID | None] = []

        async def check_token() -> None:
            token = worker_env.options[0].env["ANTHROPIC_AUTH_TOKEN"]
            resolved.append(await resolve_session_token(redis_client, token))

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            on_query=check_token,
        )

        await _run_worker(task)

        [options] = worker_env.options
        assert options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "sessions" / task.code)
        assert options.env["ANTHROPIC_BASE_URL"] == "http://llm-gateway:8320"
        assert resolved == [task.id]
        token = options.env["ANTHROPIC_AUTH_TOKEN"]
        assert await resolve_session_token(redis_client, token) is None


def _compactions(logs: Sequence[Mapping[str, Any]]) -> list[str]:
    """Аккаунты, на которых сжат контекст (событие `llm_context_compacted`)."""
    return [entry["account_id"] for entry in logs if entry["event"] == "llm_context_compacted"]


class TestAccountSwitching:
    """
    Раздел 19.7, сценарий 13 раздела 21.2: аккаунт выбирается перед каждым
    ходом, сессия при переключении не меняется, `node_logs` фиксирует аккаунт.
    """

    async def _task_with_spare(
        self,
        db_session: AsyncSession,
        nodes: int,
    ) -> tuple[Task, LlmAccount, LlmAccount]:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        start = await db_session.get(LlmAccount, task.llm_account_id)
        assert start is not None
        spare = await make_llm_account(db_session, owner_id=task.created_by, label="spare")
        for order_index in range(nodes):
            await _add_node(db_session, task, order_index=order_index)
        return task, start, spare

    async def _attempts(self, db_session: AsyncSession, task: Task) -> list[uuid.UUID | None]:
        return [account_id for account_id, _ in await self._switches(db_session, task)]

    async def _switches(
        self,
        db_session: AsyncSession,
        task: Task,
    ) -> list[tuple[uuid.UUID | None, LlmSwitchReason | None]]:
        stmt = (
            sa.select(NodeLog.llm_account_id, NodeLog.llm_switch_reason)
            .where(NodeLog.task_id == task.id)
            .order_by(NodeLog.started_at)
        )
        rows = await db_session.execute(stmt)
        return [(row.llm_account_id, row.llm_switch_reason) for row in rows]

    async def _compacted(self, db_session: AsyncSession, task: Task) -> list[bool]:
        stmt = (
            sa.select(NodeLog.llm_context_compacted)
            .where(NodeLog.task_id == task.id)
            .order_by(NodeLog.started_at)
        )
        return list((await db_session.execute(stmt)).scalars())

    @staticmethod
    async def _compact_any_context(db_session: AsyncSession) -> None:
        """Минимум контекста для сжатия — 0: в тестах промты короче порога по умолчанию."""
        settings = await get_system_settings(db_session)
        settings.llm_compact_min_context_chars = 0
        await db_session.flush()

    @pytest.mark.parametrize("compact", [True, False], ids=["compact", "no_compact"])
    async def test_threshold_switches_next_node(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        compact: bool,
    ) -> None:
        task, start, spare = await self._task_with_spare(db_session, nodes=2)
        author = await db_session.get(User, task.created_by)
        assert author is not None
        author.llm_compact_on_switch = compact
        await self._compact_any_context(db_session)
        queries = 0

        async def exhaust_start_after_first_turn() -> None:
            nonlocal queries
            queries += 1
            if queries == 1:
                start.usage_5h_pct = Decimal("95")
                start.usage_checked_at = datetime.now(UTC)
                await db_session.flush()

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(3),
            on_query=exhaust_start_after_first_turn,
        )

        with structlog.testing.capture_logs() as logs:
            await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert await self._switches(db_session, task) == [
            (start.id, None),
            (spare.id, LlmSwitchReason.THRESHOLD_5H),
        ]
        assert task.current_llm_account_id == spare.id
        assert len(worker_env.options) == 1
        # Сжатие — на прежнем аккаунте: на пороге он ещё может выполнить ход.
        compact_turns = [COMPACT_COMMAND] if compact else []
        assert worker_env.client.queries == ["шаг 0", *compact_turns, "шаг 1"]
        assert await self._compacted(db_session, task) == [False, compact]
        assert _compactions(logs) == ([str(start.id)] if compact else [])

    async def test_short_context_not_compacted_on_switch(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Раздел 19.7: контекст короче минимума из настроек при смене аккаунта не сжимается."""
        task, start, spare = await self._task_with_spare(db_session, nodes=2)
        queries = 0

        async def exhaust_start_after_first_turn() -> None:
            nonlocal queries
            queries += 1
            if queries == 1:
                start.usage_5h_pct = Decimal("95")
                start.usage_checked_at = datetime.now(UTC)
                await db_session.flush()

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=exhaust_start_after_first_turn,
        )

        with structlog.testing.capture_logs() as logs:
            await _run_worker(task)

        assert worker_env.client.queries == ["шаг 0", "шаг 1"]
        assert await self._compacted(db_session, task) == [False, False]
        assert _compactions(logs) == []
        assert any(entry["event"] == "llm_compaction_skipped_short_context" for entry in logs)

    async def test_limit_mid_turn_retried_on_other_account(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task, start, spare = await self._task_with_spare(db_session, nodes=1)
        # Вторая попытка ноды — повтор по retry-политике (раздел 11.7).
        await set_execution_settings(db_session, max_retries=2)
        await self._compact_any_context(db_session)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=[
                [make_assistant_error("rate_limit"), make_result_message(is_error=True)],
                *_results(2),
            ],
        )

        with structlog.testing.capture_logs() as logs:
            await _run_worker(task)

        await db_session.refresh(task)
        await db_session.refresh(start)
        assert task.status is TaskStatus.DONE
        assert await self._attempts(db_session, task) == [start.id, spare.id]
        assert start.status is LlmAccountStatus.RATE_LIMITED
        # Прежний аккаунт исчерпан — контекст сжимает новый.
        assert worker_env.client.queries == ["шаг 0", COMPACT_COMMAND, "шаг 0"]
        assert _compactions(logs) == [str(spare.id)]

    async def test_automatic_account_without_start(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Раздел 3.1: пустой стартовый аккаунт — первый ход на аккаунте автора."""
        task, start, _ = await self._task_with_spare(db_session, nodes=1)
        task.llm_account_id = None
        await db_session.flush()
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert worker_env.client.queries == ["шаг 0"]
        assert await self._attempts(db_session, task) == [start.id]

    async def test_no_account_fails_node(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task, start, spare = await self._task_with_spare(db_session, nodes=1)
        for account in (start, spare):
            account.status = LlmAccountStatus.DISABLED
        await db_session.flush()
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.FAILED
        assert worker_env.client.queries == []
        [message] = (
            await db_session.execute(
                sa.select(NodeLog.error_message).where(NodeLog.task_id == task.id).limit(1),
            )
        ).scalars()
        assert message == "Нет доступного LLM-аккаунта"


class TestRestartAfterClearContext:
    async def test_opens_new_session_with_bridge(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        user_files_root: Path,
    ) -> None:
        """Раздел 14.2, 11.5: после «Очистить контекст» перезапуск — новая сессия."""
        task = await _make_task(db_session, status=TaskStatus.FAILED, bridge=_BRIDGE_DOWN)
        await _add_node(db_session, task, order_index=0)
        task.last_failed_order_index = 0
        task.session_id = "sess-old"
        await db_session.flush()
        await clear_task_session_context(db_session, task=task)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task, start_after_order_index=-1)

        [options] = worker_env.options
        assert options.resume is None
        assert REMOTE_CONTROL_EXTRA_ARG in options.extra_args
        # Раздел 14.3: каталог артефактов задачи доступен сессии.
        assert options.add_dirs == [str(user_files_root / task.code)]
        await db_session.refresh(task)
        assert task.session_id == "sess-worker"
        assert task.status is TaskStatus.DONE


_ISOLATION_HEADER = "X-Tracker-Isolation-Path"


def _isolation_header(options: ClaudeAgentOptions) -> str:
    assert isinstance(options.mcp_servers, dict)
    config = options.mcp_servers["playwright"]
    assert config.get("type") == "http"
    headers = config.get("headers")
    assert isinstance(headers, dict)
    return str(headers[_ISOLATION_HEADER])


class TestStatefulMcpIsolation:
    """
    Раздел 21.2, сценарий 12 (решение 2026-10-20 — уровень backend): две
    задачи с одним MCP-сервером с состоянием получают каждая свою изоляцию
    профиля; соблюдать её на стороне сервера — дело администратора (10.2).
    """

    @pytest.mark.parametrize(
        ("isolation_mode", "path_template"),
        [
            (
                McpIsolationMode.PER_TASK_DATA_DIR,
                "{{task.repos_path}}/.mcp-profiles/{{mcp_server.name}}",
            ),
            (McpIsolationMode.ISOLATED_FLAG, None),
        ],
    )
    async def test_each_task_gets_own_profile(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
        isolation_mode: McpIsolationMode,
        path_template: str | None,
    ) -> None:
        server = McpServer(
            name="playwright",
            url="https://mcp.internal/playwright",
            auth_type=McpAuthType.NONE,
            auth_config_encrypted=encrypt(""),
            is_healthy=True,
            has_stateful_resource=True,
            isolation_mode=isolation_mode,
            isolation_path_template=path_template,
        )
        owner = await make_user(db_session)
        template = Template(name=f"tpl-{uuid.uuid4().hex[:6]}", files={}, created_by=owner.id)
        db_session.add_all([server, template])
        await db_session.flush()
        db_session.add(TemplateMcpServer(template_id=template.id, mcp_server_id=server.id))
        tasks = []
        for index in range(2):
            origin_dir = tmp_path / f"origin-{index}"
            origin_dir.mkdir()
            origin = init_bare_origin(origin_dir)
            task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
            await _add_node(db_session, task, order_index=0)
            repository = await db_session.scalar(
                sa.select(Repository)
                .join(TaskRepository, TaskRepository.repository_id == Repository.id)
                .where(TaskRepository.task_id == task.id),
            )
            assert repository is not None
            repository.default_template_id = template.id
            tasks.append(task)
        await db_session.flush()

        for task in tasks:
            worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
            await _run_worker(task)

        headers = [_isolation_header(options) for options in worker_env.options]
        if isolation_mode is McpIsolationMode.PER_TASK_DATA_DIR:
            # Профиль — внутри настоящей директории задачи (раздел 10.2, 10.3).
            assert headers == [
                f"{(worker_env.repos_root / task.code).resolve()}/.mcp-profiles/playwright"
                for task in tasks
            ]
        else:
            assert headers == ["ephemeral", "ephemeral"]
        for task in tasks:
            await db_session.refresh(task)
            assert task.status is TaskStatus.DONE


class TestNodeTimeoutWhileAwaitingDecision:
    async def test_user_wait_not_counted(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Раздел 7.3: таймаут ноды ограничивает ожидание ответа LLM — план,
        принятый позже `timeout_seconds`, не прерывает ход и не тратит попытку.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        plan_node = await _add_node(db_session, task, order_index=0, node_type=NodeType.PLAN_PROMPT)
        plan_node.prompt_template = "Составь план"
        await set_execution_settings(db_session, timeout_seconds=1, max_retries=1)
        await db_session.flush()

        async def user_decides_late(*_args: Any, **_kwargs: Any) -> bool:
            await asyncio.sleep(1.5)
            pending = await db_session.scalar(
                sa.select(NodeLog).where(NodeLog.status == NodeLogStatus.AWAITING_DECISION),
            )
            assert pending is not None
            pending.user_input_text = encode_decision(PlanDecisionOption.ACCEPT_AUTO)
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, user_decides_late)

        async def agent_exits_plan_mode() -> None:
            if len(worker_env.client.queries) != 1:
                return
            can_use_tool = worker_env.options[0].can_use_tool
            assert can_use_tool is not None
            await can_use_tool("ExitPlanMode", {"plan": "1. Шаг"}, ToolPermissionContext())

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=agent_exits_plan_mode,
        )

        await asyncio.wait_for(_run_worker(task), timeout=30)

        logs = (
            (await db_session.execute(sa.select(NodeLog).where(NodeLog.task_id == task.id)))
            .scalars()
            .all()
        )
        assert [(log.attempt_number, log.status) for log in logs] == [(1, NodeLogStatus.SUCCESS)]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE


class TestHistoryRetention:
    async def test_set_before_session_starts(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
    ) -> None:
        """Раздел 6.4: CLI не должен удалить историю, пока задача существует."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        config_dir = tmp_path / "sessions" / task.code
        account = await make_llm_account(db_session, owner_id=task.created_by)
        task.llm_account_id = account.id
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        settings = json.loads((config_dir / "settings.json").read_text())
        assert settings["cleanupPeriodDays"] == DEFAULT_HISTORY_RETENTION_DAYS


class TestSessionHeartbeat:
    async def test_alive_during_run_cleared_after(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
    ) -> None:
        """Раздел 6.6: мониторинг моста видит воркер по пульсу."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        observed: list[bool] = []

        async def check_heartbeat() -> None:
            observed.append(await is_session_alive(redis_client, task.id))

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=check_heartbeat,
        )

        await _run_worker(task)

        assert observed == [True]
        assert not await is_session_alive(redis_client, task.id)


class TestRateLimitEvents:
    async def test_account_marked_rate_limited(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
    ) -> None:
        """Раздел 16.2: CLI сообщил об упоре в лимит — аккаунт задачи `rate_limited`."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        account = await make_llm_account(db_session, owner_id=task.created_by)
        task.llm_account_id = account.id
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=[
                [make_rate_limit_event("rejected", resets_at=1_900_000_000), make_result_message()],
            ],
        )

        await _run_worker(task)

        await db_session.refresh(account)
        assert account.status is LlmAccountStatus.RATE_LIMITED
        assert account.rate_limit_resets_at is not None


class TestPlanRevision:
    async def test_revise_does_not_consume_retries(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Раздел 21.2, сценарий 3: «Доработать план» возвращает агента к плану
        в той же попытке — при `max_retries = 1` нода всё равно проходит.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        plan_node = await _add_node(db_session, task, order_index=0, node_type=NodeType.PLAN_PROMPT)
        plan_node.prompt_template = "Составь план"
        await db_session.flush()
        decisions = iter(
            [
                encode_decision(PlanDecisionOption.REVISE, feedback_text="добавь тесты"),
                encode_decision(PlanDecisionOption.ACCEPT_DEFAULT),
            ],
        )
        denials: list[str] = []

        async def user_decides(*_args: Any, **_kwargs: Any) -> bool:
            pending = await db_session.scalar(
                sa.select(NodeLog).where(NodeLog.status == NodeLogStatus.AWAITING_DECISION),
            )
            assert pending is not None
            pending.user_input_text = next(decisions)
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, user_decides)

        async def agent_plans_twice() -> None:
            if len(worker_env.client.queries) != 1:
                return
            can_use_tool = worker_env.options[0].can_use_tool
            assert can_use_tool is not None
            for plan in ("1. Сделать", "1. Сделать\n2. Покрыть тестами"):
                result = await can_use_tool("ExitPlanMode", {"plan": plan}, ToolPermissionContext())
                if result.behavior == "deny":
                    denials.append(result.message)

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=agent_plans_twice,
        )

        await _run_worker(task)

        assert denials == [f"{PLAN_REVISE_DENIED}: добавь тесты", PLAN_ACCEPTED_MESSAGE]
        assert worker_env.client.permission_modes == ["plan", "default"]
        logs = (
            (await db_session.execute(sa.select(NodeLog).where(NodeLog.task_id == task.id)))
            .scalars()
            .all()
        )
        assert [(log.attempt_number, log.status) for log in logs] == [(1, NodeLogStatus.SUCCESS)]
        assert logs[0].pending_plan_text == "1. Сделать\n2. Покрыть тестами"
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE


class TestAllNodeTypesPipeline:
    async def test_outputs_flow_and_disabled_node_skipped(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """
        Раздел 21.2, сценарий 1: пять типов нод, `{{node.script_output}}` и
        `{{node.plan_text}}` передаются дальше, отключённая нода не
        выполняется, после `clear_context` пайплайн продолжает новая сессия.
        """
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        task.auto_accept_plan = True
        script = await _add_node(db_session, task, order_index=0, node_type=NodeType.SCRIPT)
        script.script_language = ScriptLanguage.PYTHON
        script.script_content = 'print("42")'
        templates = {
            1: (NodeType.PLAIN_PROMPT, "Вывод скрипта: {{node.script_output}}"),
            2: (NodeType.PLAIN_PROMPT, "Отключённая нода"),
            3: (NodeType.PLAN_PROMPT, "Составь план"),
            4: (NodeType.PLAIN_PROMPT, "Реализуй: {{node.plan_text}}"),
            5: (NodeType.CLEAR_CONTEXT, None),
            6: (NodeType.PLAIN_PROMPT, "После очистки контекста"),
        }
        nodes = {}
        for order_index, (node_type, template) in templates.items():
            node = await _add_node(db_session, task, order_index=order_index, node_type=node_type)
            node.prompt_template = template
            nodes[order_index] = node
        disabled = await db_session.scalar(
            sa.select(TaskNode).where(TaskNode.node_id == nodes[2].id),
        )
        assert disabled is not None
        disabled.is_enabled = False
        await db_session.flush()

        async def agent_exits_plan_mode() -> None:
            if worker_env.client.queries[-1] == "Составь план":
                can_use_tool = worker_env.options[0].can_use_tool
                assert can_use_tool is not None
                await can_use_tool("ExitPlanMode", {"plan": "1. Шаг"}, ToolPermissionContext())

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(4),
            on_query=agent_exits_plan_mode,
        )

        await _run_worker(task)

        assert worker_env.client.queries == [
            "Вывод скрипта: 42\n",
            "Составь план",
            implementation_prompt("1. Шаг"),
            "Реализуй: 1. Шаг",
        ]
        [(args, kwargs)] = worker_env.enqueued
        assert kwargs == {"start_after_order_index": 5, "continuation": True}

        continuation = FakeClaudeAgentClient(messages_per_query=_results(1))
        worker_env.client = continuation
        await _run_worker(task, **kwargs)

        assert continuation.queries == ["После очистки контекста"]
        node_ids = (
            (await db_session.execute(sa.select(NodeLog.node_id).where(NodeLog.task_id == task.id)))
            .scalars()
            .all()
        )
        assert nodes[2].id not in node_ids
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE


class TestFailureKinds:
    """Раздел 17.3 на уровне воркера задачи."""

    async def test_permanent_fails_task(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[NotificationEvent] = []

        async def record(_db: AsyncSession, *, event: NotificationEvent, **_: object) -> None:
            events.append(event)

        monkeypatch.setattr(task_status_module, "notify_task_event", record)
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await set_execution_settings(db_session, max_retries=3)
        failing_turn: list[Message] = [
            make_assistant_error("authentication_failed"),
            make_result_message(is_error=True, session_id="sess-worker"),
        ]
        worker_env.client = FakeClaudeAgentClient(messages_per_query=[failing_turn] * 3)

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.FAILED
        assert len(worker_env.client.queries) == 1
        assert NotificationEvent.FAILED in events

    async def test_crashed_cli_resumes_same_session(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        await set_execution_settings(db_session, max_retries=2)
        crashed = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            failures_per_query={1: ProcessError("CLI упал", exit_code=1)},
        )
        replacement = FakeClaudeAgentClient(messages_per_query=_results(1))
        worker_env.queued_clients = [crashed, replacement]

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert replacement.queries == ["шаг 1"]
        assert worker_env.options[-1].resume == "sess-worker"
        # Восстановленный CLI — снова в контейнере сессии (раздел 19.3).
        assert_cli_in_session_container(worker_env.options[-1], task.id)


class TestWithoutLlmAccount:
    async def test_scripts_only_pipeline_done(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Раздел 3.1: задача из одних скриптов работает без LLM-аккаунта и без CLI."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED, with_llm_account=False)
        script = await _add_node(db_session, task, order_index=0, node_type=NodeType.SCRIPT)
        script.script_language = ScriptLanguage.PYTHON
        script.script_content = 'print("ok")'
        await db_session.flush()

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert worker_env.options == []
        assert task.remote_control_status is not RemoteControlStatus.CONNECTED


class TestPauseAfterNode:
    """Раздел 13.1, 14.1: отметка «пауза после» — та же пауза, что по кнопке."""

    async def test_dialog_on_pause_then_resume(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0, pause_after=True)
        await _add_node(db_session, task, order_index=1)

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            await _enqueue_freeform(db_session, task, "уточняющий вопрос")
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(3))

        await _run_worker(task)

        assert observed == [TaskStatus.PAUSED]
        assert worker_env.client.queries == ["шаг 0", "уточняющий вопрос", "шаг 1"]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE

    @pytest.mark.parametrize("interrupt_at", ["node", "pause"])
    async def test_interrupt_does_not_block_prompt_on_pause(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        interrupt_at: str,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0, pause_after=True)
        await _add_node(db_session, task, order_index=1)

        original_pause = session_worker._SessionControl.pause_after_node

        async def stop_after_node(control: session_worker._SessionControl) -> Any:
            if interrupt_at == "node":
                await request_task_control(redis_client, task.id, TaskControlCommand.INTERRUPT)
            return await original_pause(control)

        monkeypatch.setattr(session_worker._SessionControl, "pause_after_node", stop_after_node)

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert task.status is TaskStatus.PAUSED
            if len(observed) == 1:
                if interrupt_at == "pause":
                    await request_task_control(redis_client, task.id, TaskControlCommand.INTERRUPT)
                await _enqueue_freeform(db_session, task, "промпт после остановки")
            else:
                assert len(observed) == 2, "Очередь не должна пропускать промпт снова"
                assert worker_env.client.queries == ["шаг 0", "промпт после остановки"]
                assert await read_task_control(redis_client, task.id) is None
                await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(3))
        async with asyncio.timeout(10):
            await _run_worker(task)
        assert observed == [TaskStatus.PAUSED, TaskStatus.PAUSED]
        assert worker_env.client.queries == ["шаг 0", "промпт после остановки", "шаг 1"]
        requests = await db_session.scalars(
            sa.select(TaskManualRequestQueue).where(TaskManualRequestQueue.task_id == task.id)
        )
        assert [request.status for request in requests] == [ManualRequestStatus.DONE]

    @pytest.mark.parametrize(
        ("command", "final_status", "resume_at"),
        [
            (TaskControlCommand.RESUME, TaskStatus.DONE, None),
            (TaskControlCommand.STOP, TaskStatus.DONE, None),
        ],
        ids=["resume", "stop"],
    )
    async def test_pause_after_last_node(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        command: TaskControlCommand,
        final_status: TaskStatus,
        resume_at: int | None,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0, pause_after=True)

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            await request_task_control(redis_client, task.id, command)

        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        # Пауза наступает до пуша и `done`.
        assert observed == [TaskStatus.PAUSED]
        await db_session.refresh(task)
        assert task.status is final_status
        assert task.last_failed_order_index == resume_at

    async def test_button_pause_not_doubled(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0, pause_after=True)
        await _add_node(db_session, task, order_index=1)

        async def user_presses_pause() -> None:
            if len(worker_env.client.queries) == 1:
                await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)

        async def while_paused(observed: list[TaskStatus]) -> None:
            observed.append(TaskStatus.PAUSED)
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=user_presses_pause,
        )

        await _run_worker(task)

        assert observed == [TaskStatus.PAUSED]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE

    async def test_custom_prompt_then_dialog(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Раздел 1.2, сценарий 2: свой промт с вопросами, ответы в диалоге, дальше пайплайн."""
        task = await _make_task(db_session, status=TaskStatus.NEW)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        first = await db_session.scalar(
            sa.select(TaskNode).where(TaskNode.task_id == task.id, TaskNode.order_index == 0),
        )
        assert first is not None
        await add_custom_task_node(
            db_session,
            task=task,
            after_task_node_id=first.id,
            draft=CustomNodeDraft(
                name="Вопросы",
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template="задай вопросы",
            ),
            pause_after=True,
        )
        task.status = TaskStatus.QUEUED
        await db_session.commit()

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            await _enqueue_freeform(db_session, task, "ответы на вопросы")
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(4))

        await _run_worker(task)

        assert observed == [TaskStatus.PAUSED]
        assert worker_env.client.queries == [
            "шаг 0",
            "задай вопросы",
            "ответы на вопросы",
            "шаг 1",
        ]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE


class TestLimitWait:
    """
    Раздел 19.7 «Ожидание лимита»: все аккаунты на пороге — задача уходит в
    `awaiting_limit` до записи `node_logs` и после сброса продолжает ту же
    ноду в той же сессии и в прежнем статусе.
    """

    async def _waiting_task(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        *,
        nodes: int = 2,
    ) -> tuple[Task, LlmAccount]:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        account = await db_session.get(LlmAccount, task.llm_account_id)
        assert account is not None
        for order_index in range(nodes):
            await _add_node(db_session, task, order_index=order_index)

        async def reach_threshold() -> None:
            account.usage_5h_pct = Decimal("95")
            account.usage_5h_resets_at = _LIMIT_RESET
            account.usage_checked_at = datetime.now(UTC)
            await db_session.flush()

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            on_query=reach_threshold,
        )
        return task, account

    async def _reset_limit(self, db_session: AsyncSession, account: LlmAccount) -> None:
        account.usage_5h_pct = Decimal("0")
        account.usage_5h_resets_at = None
        account.window_started_at = None
        await db_session.flush()

    async def _resume(self, task: Task) -> None:
        await session_worker._run_task_session_async(
            task.id,
            start_after_order_index=None,
            continuation=False,
            limit_resume=True,
        )

    async def _pipeline_logs(self, db_session: AsyncSession, task: Task) -> int:
        count = await db_session.scalar(
            sa.select(sa.func.count(NodeLog.id)).where(NodeLog.task_id == task.id),
        )
        return int(count or 0)

    async def test_waits_before_node_then_continues(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task, account = await self._waiting_task(db_session, worker_env)

        await _run_worker(task)

        await db_session.refresh(task)
        assert (task.status, task.limit_wait_from_status) == (
            TaskStatus.AWAITING_LIMIT,
            TaskStatus.IN_PROGRESS,
        )
        assert (task.limit_wait_until, task.limit_wait_order_index) == (_LIMIT_RESET, 1)
        assert task.session_id == "sess-worker"
        assert await self._pipeline_logs(db_session, task) == 1
        assert worker_env.enqueued == [([str(task.id)], {"limit_resume": True})]

        await self._reset_limit(db_session, account)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
        await self._resume(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert worker_env.client.queries == ["шаг 1"]
        assert worker_env.options[-1].resume == "sess-worker"
        assert (task.limit_wait_from_status, task.limit_wait_until) == (None, None)

    async def test_waits_before_conflict_resolution(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task, account = await self._waiting_task(db_session, worker_env)

        async def threshold_and_conflict() -> None:
            account.usage_5h_pct = Decimal("95")
            account.usage_5h_resets_at = _LIMIT_RESET
            account.usage_checked_at = datetime.now(UTC)
            await db_session.flush()
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.REBASE_CONFLICT,
            )

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=threshold_and_conflict,
        )

        await _run_worker(task)

        await db_session.refresh(task)
        assert (task.status, task.limit_wait_from_status) == (
            TaskStatus.AWAITING_LIMIT,
            TaskStatus.REBASE_CONFLICT,
        )
        assert worker_env.client.queries == ["шаг 0"]

    async def test_clear_context_not_gated(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Очистка контекста модели не нужна — ворот лимита перед ней нет."""
        task, _ = await self._waiting_task(db_session, worker_env, nodes=1)
        await _add_node(db_session, task, order_index=1, node_type=NodeType.CLEAR_CONTEXT)
        await _add_node(db_session, task, order_index=2)

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.IN_PROGRESS
        assert worker_env.enqueued == [
            ([str(task.id)], {"start_after_order_index": 1, "continuation": True}),
        ]

    async def test_plan_prompt_waits(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Свободен лишь аккаунт без план-режима — нода `plan_prompt` ждёт сброса."""
        task, _ = await self._waiting_task(db_session, worker_env, nodes=1)
        plan = await _add_node(db_session, task, order_index=1, node_type=NodeType.PLAN_PROMPT)
        plan.prompt_template = "план"
        await make_llm_account(
            db_session,
            owner_id=task.created_by,
            provider="xai",
            default_model="grok-5",
            label="grok",
        )

        await _run_worker(task)

        await db_session.refresh(task)
        assert (task.status, task.limit_wait_order_index) == (TaskStatus.AWAITING_LIMIT, 1)
        assert worker_env.client.queries == ["шаг 0"]

    async def test_retry_count_kept(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Попытка, ждавшая сброса, — вторая из двух: после сброса повторов больше нет."""
        task, account = await self._waiting_task(db_session, worker_env, nodes=0)
        await _add_node(db_session, task, order_index=0)
        await set_execution_settings(db_session, max_retries=2)
        failing_turn: list[Message] = [
            make_assistant_error("server_error"),
            make_result_message(is_error=True, session_id="sess-worker"),
        ]

        async def reach_threshold() -> None:
            account.usage_5h_pct = Decimal("95")
            account.usage_5h_resets_at = _LIMIT_RESET
            account.usage_checked_at = datetime.now(UTC)
            await db_session.flush()

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=[failing_turn],
            on_query=reach_threshold,
        )
        await _run_worker(task)
        await db_session.refresh(task)
        assert (task.status, task.limit_wait_attempt) == (TaskStatus.AWAITING_LIMIT, 2)

        await self._reset_limit(db_session, account)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=[failing_turn] * 2)
        await self._resume(task)

        await db_session.refresh(task)
        attempts = await db_session.scalars(
            sa.select(NodeLog.attempt_number)
            .where(NodeLog.task_id == task.id)
            .order_by(NodeLog.attempt_number),
        )
        assert task.status is TaskStatus.FAILED
        assert list(attempts) == [1, 2]
        assert task.limit_wait_attempt is None

    async def test_resume_still_at_threshold_waits_again(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task, _ = await self._waiting_task(db_session, worker_env)
        await _run_worker(task)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=[])

        await self._resume(task)

        await db_session.refresh(task)
        assert (task.status, task.limit_wait_order_index) == (TaskStatus.AWAITING_LIMIT, 1)
        assert worker_env.client.queries == []

    @pytest.mark.parametrize(
        ("command", "status", "from_status"),
        [
            (TaskControlCommand.STOP, TaskStatus.DONE, None),
            (TaskControlCommand.INTERRUPT, TaskStatus.PAUSED, None),
            (TaskControlCommand.PAUSE, TaskStatus.AWAITING_LIMIT, TaskStatus.PAUSED),
        ],
        ids=["complete", "interrupt", "pause"],
    )
    async def test_pending_command(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        command: TaskControlCommand,
        status: TaskStatus,
        from_status: TaskStatus | None,
    ) -> None:
        restorations: list[dict[str, Any]] = []
        monkeypatch.setattr(
            session_worker.restore_paused_task, "apply_async", lambda **kw: restorations.append(kw)
        )
        task, _ = await self._waiting_task(db_session, worker_env)

        async def ask_on_gate() -> datetime | None:
            await request_task_control(redis_client, task.id, command)
            return _LIMIT_RESET

        monkeypatch.setattr(
            TaskAccountRouter,
            "limit_gate",
            lambda _self, **_kwargs: ask_on_gate(),
        )
        await _run_worker(task)

        await db_session.refresh(task)
        assert (task.status, task.limit_wait_from_status) == (status, from_status)
        assert task.last_failed_order_index is None
        assert restorations == (
            [{"args": [str(task.id)], "countdown": 2}]
            if command is TaskControlCommand.INTERRUPT
            else []
        )

    async def test_paused_wait_resumes_on_pause(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, account = await self._waiting_task(db_session, worker_env)
        await _run_worker(task)
        await db_session.refresh(task)
        task.limit_wait_from_status = TaskStatus.PAUSED
        await self._reset_limit(db_session, account)

        async def user_resumes(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        observed = _patch_pause_wait(monkeypatch, user_resumes)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))
        await self._resume(task)

        await db_session.refresh(task)
        assert observed == [TaskStatus.PAUSED]
        assert task.status is TaskStatus.DONE
        assert worker_env.client.queries == ["шаг 1"]

    async def test_manual_request_stays_queued(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        task, account = await self._waiting_task(db_session, worker_env)

        async def threshold_then_request() -> None:
            account.usage_5h_pct = Decimal("95")
            account.usage_5h_resets_at = _LIMIT_RESET
            account.usage_checked_at = datetime.now(UTC)
            await db_session.flush()
            await _enqueue_freeform(db_session, task, "вопрос")

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(1),
            on_query=threshold_then_request,
        )

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.AWAITING_LIMIT
        statuses = (
            await db_session.execute(
                sa.select(TaskManualRequestQueue.status).where(
                    TaskManualRequestQueue.task_id == task.id,
                ),
            )
        ).scalars()
        assert list(statuses) == [ManualRequestStatus.QUEUED]

    @pytest.mark.parametrize("status", [TaskStatus.IN_PROGRESS, TaskStatus.FAILED])
    async def test_redelivery_without_wait_ignored(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        status: TaskStatus,
    ) -> None:
        task = await _make_task(db_session, status=status)
        await _add_node(db_session, task, order_index=0)

        await self._resume(task)

        await db_session.refresh(task)
        assert task.status is status
        assert worker_env.options == []

    async def test_refining_chat_waits_and_returns(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.REFINING)
        account = await db_session.get(LlmAccount, task.llm_account_id)
        assert account is not None
        account.usage_5h_pct = Decimal("95")
        account.usage_5h_resets_at = _LIMIT_RESET
        account.usage_checked_at = datetime.now(UTC)
        await _enqueue_freeform(db_session, task, "уточни")
        chats: list[str] = []
        monkeypatch.setattr(
            session_worker.run_task_session,
            "delay",
            lambda task_id, **kwargs: chats.append(task_id) if kwargs.get("chat_only") else None,
        )

        await session_worker._run_task_session_async(
            task.id,
            start_after_order_index=None,
            continuation=False,
            chat_only=True,
        )

        await db_session.refresh(task)
        assert (task.status, task.limit_wait_from_status) == (
            TaskStatus.AWAITING_LIMIT,
            TaskStatus.REFINING,
        )
        assert (task.chat_active, task.limit_wait_order_index) == (False, None)
        assert worker_env.client.queries == []

        await self._reset_limit(db_session, account)
        await self._resume(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.REFINING
        assert chats == [str(task.id)]


class TestRepositoryAddedDuringRun:
    """Раздел 3.2: репозиторий, добавленный во время прогона, — до следующей ноды."""

    async def _add_repository(
        self,
        db_session: AsyncSession,
        *,
        task: Task,
        git_url: str,
    ) -> TaskRepository:
        repository = await make_repository(db_session, name="frontend", git_url=git_url)
        task_repository = TaskRepository(
            task_id=task.id,
            repository_id=repository.id,
            role=RepositoryRole.READ_ONLY,
            branch_name=build_branch_name(task.code),
            base_branch="main",
        )
        db_session.add(task_repository)
        await db_session.flush()
        return task_repository

    @pytest.mark.parametrize("clonable", [True, False])
    async def test_cloned_before_next_node(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
        *,
        clonable: bool,
    ) -> None:
        task = await _make_task(
            db_session,
            status=TaskStatus.QUEUED,
            origin=init_bare_origin(tmp_path),
        )
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        second_origin = tmp_path / "second"
        second_origin.mkdir()
        git_url = str(init_bare_origin(second_origin)) if clonable else str(tmp_path / "x.git")
        added: list[TaskRepository] = []

        async def repository_added_during_first_node() -> None:
            if len(worker_env.client.queries) == 1:
                added.append(await self._add_repository(db_session, task=task, git_url=git_url))

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=repository_added_during_first_node,
        )

        await _run_worker(task)

        # Сбой клона прогон не роняет — задача доходит до конца.
        assert await _refreshed_status(db_session, task) is TaskStatus.DONE
        first, second = worker_env.client.queries
        assert first == "шаг 0"
        frontend_dir = worker_env.repos_root / task.code / "frontend"
        await db_session.refresh(added[0])
        if clonable:
            assert second.endswith("\n\nшаг 1")
            assert f"- frontend (read-only, changes are not pushed): {frontend_dir}" in second
            assert (frontend_dir / ".git").exists()
            assert added[0].cloned_at is not None
        else:
            assert second == "шаг 1"
            assert added[0].cloned_at is None

    @pytest.mark.parametrize("session_id", [None, "sess-old"])
    async def test_added_before_run_announced_to_resumed_session(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
        session_id: str | None,
    ) -> None:
        task = await _make_task(
            db_session,
            status=TaskStatus.QUEUED,
            origin=init_bare_origin(tmp_path),
        )
        task.session_id = session_id
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        [query] = worker_env.client.queries
        assert query.endswith("шаг 0")
        assert (f"- {_REPOSITORY_NAME} (read-write)" in query) is (session_id is not None)


# --- Влитие промта из очереди в идущий ход (раздел 7.3) ---


def _long_turn(messages: int = 6) -> list[Message]:
    """Ход из нескольких сообщений: между ними сессия принимает влитое сообщение."""
    return [
        *[
            AssistantMessage(content=[TextBlock(text=f"шаг {i}")], model="claude")
            for i in range(messages)
        ],
        make_result_message(session_id="sess-worker"),
    ]


class TestInjection:
    """Влитие промта из очереди в идущий ход (раздел 7.3)."""

    async def test_inject_into_running_turn(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
    ) -> None:
        """API → Redis → воркер: влитый промт идёт в идущий ход, а не отдельным запросом."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        replies: list[InjectionReply] = []

        async def user_queues_and_injects() -> None:
            await _enqueue_freeform(db_session, task, "поправка по ходу")

            async def press_inject() -> None:
                await asyncio.sleep(0.4)
                replies.append(
                    await send_injection_command(redis_client, task.id, InjectionAction.INJECT)
                )

            replies_task.append(asyncio.ensure_future(press_inject()))

        replies_task: list[asyncio.Future[None]] = []
        fake = FakeClaudeAgentClient(
            messages_per_query=[_long_turn()],
            on_query=user_queues_and_injects,
        )
        fake.message_delay_seconds = 0.2
        worker_env.client = fake

        await _run_worker(task)
        await asyncio.gather(*replies_task)

        assert [reply.ok for reply in replies] == [True]
        assert [text for text, _ in fake.injected] == ["поправка по ходу"]
        # Влитый промт — не отдельный запрос: сессия получила только ход ноды.
        assert fake.queries == ["шаг 0"]
        request = (
            await db_session.scalars(
                sa.select(TaskManualRequestQueue).where(TaskManualRequestQueue.task_id == task.id)
            )
        ).one()
        await db_session.refresh(request)
        assert request.status is ManualRequestStatus.DONE
        feed = (
            await db_session.scalars(
                sa.select(NodeLog).where(
                    NodeLog.task_id == task.id,
                    NodeLog.trigger_type == NodeLogTriggerType.FREEFORM_MANUAL,
                )
            )
        ).all()
        assert [log.rendered_prompt for log in feed] == ["поправка по ходу"]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE

    async def test_orphan_injected_requeued(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        """Воркер упал после влития: на старте сессии промт возвращается в очередь и выполняется."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        db_session.add(
            TaskManualRequestQueue(
                task_id=task.id,
                request_type=ManualRequestType.FREEFORM_PROMPT,
                raw_prompt_text="застрявший промт",
                requested_by=task.created_by,
                status=ManualRequestStatus.INJECTED,
                requested_at=datetime.now(UTC),
            )
        )
        await db_session.flush()
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(2))

        await _run_worker(task)

        # Вернувшийся в очередь запрос идёт раньше первой ноды: очередь — прежде следующей ноды.
        assert worker_env.client.queries == ["застрявший промт", "шаг 0"]
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE

    async def test_listener_failure_keeps_task(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Сбой слушателя команд влития не роняет прогон: задача доходит до «Готово»."""
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)

        async def broken_listener(*_args: Any, **_kwargs: Any) -> None:
            raise ConnectionError("redis недоступен")

        monkeypatch.setattr(session_worker, "serve_injection_commands", broken_listener)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1))

        await _run_worker(task)

        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE

    async def test_cancel_during_listener_stop_is_kept(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Отмену самой сессии, пришедшую пока останавливается слушатель, не глотаем."""
        task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
        started = asyncio.Event()
        stopping = asyncio.Event()

        async def slow_listener(*_args: Any, **_kwargs: Any) -> None:
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                stopping.set()
                await asyncio.sleep(0.3)  # слушатель останавливается не мгновенно
                raise

        monkeypatch.setattr(session_worker, "serve_injection_commands", slow_listener)

        async def run_session() -> None:
            async with session_worker._serving_injections(  # noqa: SLF001
                db_session,
                task_id=task.id,
                redis_client=redis_client,
                injector=PromptInjector(task_id=task.id, session_factory=lambda: db_session),
                enabled=True,
            ):
                await started.wait()

        outer = asyncio.ensure_future(run_session())
        await stopping.wait()
        outer.cancel()

        with pytest.raises(asyncio.CancelledError):
            await outer


class TestContinueAfterFailure:
    @pytest.fixture
    async def failed_rebase_task(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        tmp_path: Path,
    ) -> tuple[Task, Path, Path]:
        origin = init_bare_origin(tmp_path)
        task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        repo_dir = worker_env.repos_root / task.code / _REPOSITORY_NAME

        async def conflict_appears() -> None:
            if len(worker_env.client.queries) != 1:
                return
            (repo_dir / "README.md").write_text("изменение дочерней задачи\n")
            run_command("git", "add", "README.md", cwd=repo_dir)
            run_command("git", *GIT_AUTHOR_ARGS, "commit", "-m", "работа агента", cwd=repo_dir)
            _push_conflicting_base_update(tmp_path, origin)
            await db_session.execute(
                sa.update(TaskRepository)
                .where(TaskRepository.task_id == task.id)
                .values(merge_status=MergeStatus.CONFLICT),
            )
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.REBASE_CONFLICT,
            )

        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=conflict_appears,
        )
        await _run_worker(task)
        assert await _refreshed_status(db_session, task) is TaskStatus.FAILED
        return task, repo_dir, origin

    @pytest.mark.parametrize("restore_session", [False, True])
    @pytest.mark.parametrize(
        ("command", "fix_conflict"),
        [
            (TaskControlCommand.RESUME, True),
            (TaskControlCommand.RESUME, False),
            (TaskControlCommand.STOP, False),
        ],
    )
    async def test_rebase_on_resume(
        self,
        *,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        failed_rebase_task: tuple[Task, Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        command: TaskControlCommand,
        fix_conflict: bool,
        restore_session: bool,
    ) -> None:
        task, repo_dir, origin = failed_rebase_task
        assert task.finished_at is not None
        failure_at = task.finished_at.isoformat()

        async def user_fixes_conflict() -> None:
            if not fix_conflict or len(worker_env.client.queries) != 1:
                return
            run_command("git", "fetch", "origin", "main", cwd=repo_dir)
            subprocess.run(
                ["git", *GIT_AUTHOR_ARGS, "rebase", "origin/main"],
                cwd=repo_dir,
                capture_output=True,
                check=False,
            )
            (repo_dir / "README.md").write_text("обе правки объединены\n")
            run_command("git", "add", "README.md", cwd=repo_dir)
            run_command(
                "git",
                *GIT_AUTHOR_ARGS,
                "-c",
                "core.editor=true",
                "rebase",
                "--continue",
                cwd=repo_dir,
            )

        prompt = "Исправь конфликт с учётом обеих правок"

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert task.status is TaskStatus.PAUSED
            if len(observed) == 1:
                assert worker_env.client.queries == []
                await _enqueue_freeform(db_session, task, prompt)
            else:
                # Промпт уже выполнен, но автоматический ребейз ещё не запускался.
                assert worker_env.client.queries == [prompt]
                await request_task_control(redis_client, task.id, command)

        async def stop_container(_task_id: uuid.UUID, *, task_code: str | None = None) -> None:
            pass

        monkeypatch.setattr(session_worker, "stop_task_session_containers", stop_container)
        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=user_fixes_conflict,
        )
        if restore_session:
            # Смена статуса уже зафиксирована, но воркер перезапустился до открытия чата.
            await pause_after_failure(
                db_session,
                task_id=task.id,
                expected_failure_at=failure_at,
            )
            await session_worker._restore_paused_task(task.id)
        else:
            await session_worker._continue_failed_task(task.id, failure_at)
        assert observed == [TaskStatus.PAUSED, TaskStatus.PAUSED]
        await db_session.refresh(task)
        repository = await db_session.scalar(
            sa.select(TaskRepository).where(TaskRepository.task_id == task.id),
        )
        assert repository is not None
        if fix_conflict:
            assert task.status is TaskStatus.DONE
            assert worker_env.client.queries == [prompt, "шаг 1"]
            branch = build_branch_name(task.code)
            assert run_command("git", "show", f"{branch}:README.md", cwd=origin) == (
                "обе правки объединены\n"
            )
        elif command is TaskControlCommand.STOP:
            assert task.status is TaskStatus.DONE
            assert worker_env.client.queries == [prompt]
            assert repository.pushed_at is None
        else:
            assert task.status is TaskStatus.FAILED
            assert len(worker_env.client.queries) == 2
            assert worker_env.client.queries[0] == prompt
            assert "rebase" in worker_env.client.queries[1]
            assert repository.merge_status is MergeStatus.CONFLICT
            assert repository.pushed_at is None

    async def test_prompt_then_next_node(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.FAILED)
        failed_node = await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)
        task.last_failed_order_index = 0
        task.finished_at = datetime.now(UTC)
        task.session_id = "session-before-failure"
        task.manual_requests_closed = True
        failure_at = task.finished_at.isoformat()
        failed_log = NodeLog(
            task_id=task.id,
            node_id=failed_node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.FAILED,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db_session.add(failed_log)
        await db_session.commit()

        async def stop_container(_task_id: uuid.UUID, *, task_code: str | None = None) -> None:
            pass

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert task.status is TaskStatus.PAUSED
            assert worker_env.client.queries == []
            assert task.manual_requests_closed is False
            await _enqueue_freeform(db_session, task, "исправь причину ошибки")
            await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)

        monkeypatch.setattr(session_worker, "stop_task_session_containers", stop_container)
        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(2))
        await session_worker._continue_failed_task(task.id, failure_at)

        assert observed == [TaskStatus.PAUSED]
        assert worker_env.client.queries == ["исправь причину ошибки", "шаг 1"]
        assert worker_env.options[0].resume == "session-before-failure"
        assert task.status is TaskStatus.DONE
        assert failed_log.status is NodeLogStatus.FAILED
        binding = await db_session.scalar(
            sa.select(TaskNode).where(TaskNode.task_id == task.id, TaskNode.order_index == 0)
        )
        assert binding is not None and binding.is_enabled is False
        assert failed_node.is_skipped is False


class TestDeployPause:
    async def test_waits_to_resume(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        await _add_node(db_session, task, order_index=1)

        async def pause_before_deploy() -> None:
            if len(worker_env.client.queries) == 1:
                await request_task_control(redis_client, task.id, TaskControlCommand.PAUSE)
                await redis_client.set(MAINTENANCE_KEY, "1", ex=60)

        async def during_deploy(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert task.status == TaskStatus.PAUSED
            assert worker_env.client.queries == ["шаг 0"]
            if len(observed) == 1:
                await request_task_control(redis_client, task.id, TaskControlCommand.RESUME)
            else:
                await redis_client.delete(MAINTENANCE_KEY)

        observed = _patch_pause_wait(monkeypatch, during_deploy)
        worker_env.client = FakeClaudeAgentClient(
            messages_per_query=_results(2),
            on_query=pause_before_deploy,
        )
        await _run_worker(task)
        assert observed == [TaskStatus.PAUSED, TaskStatus.PAUSED]
        assert worker_env.client.queries == ["шаг 0", "шаг 1"]
        await db_session.refresh(task)
        assert task.status == TaskStatus.DONE


class TestInterruptedPipeline:
    @pytest.mark.parametrize("resume", [False, True], ids=["complete", "resume_same_node"])
    @pytest.mark.parametrize("phase", ["pipeline", "free_prompt", "last_prompt"])
    async def test_pause_and_finish(
        self,
        *,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        resume: bool,
        phase: str,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        if phase != "last_prompt":
            await _add_node(db_session, task, order_index=1)
        manual = phase != "pipeline"
        pending: list[asyncio.Future[None]] = []

        async def press_stop() -> None:
            await asyncio.sleep(0.1)
            await request_task_control(redis_client, task.id, TaskControlCommand.INTERRUPT)
            worker_env.client.message_delay_seconds = 0

        async def on_query() -> None:
            if manual and len(worker_env.client.queries) == 1:
                await _enqueue_freeform(db_session, task, "ручной промт")
            if len(worker_env.client.queries) == (2 if manual else 1):
                worker_env.client.message_delay_seconds = 30
                pending.append(asyncio.ensure_future(press_stop()))

        async def while_paused(observed: list[TaskStatus]) -> None:
            await db_session.refresh(task)
            observed.append(task.status)
            assert task.finished_at is None
            assert task.manual_requests_closed is False
            assert not pushed
            command = TaskControlCommand.RESUME if resume else TaskControlCommand.STOP
            await request_task_control(redis_client, task.id, command)

        pushed: list[bool] = []

        async def record_push(*args: Any, **kwargs: Any) -> None:
            pushed.append(True)

        monkeypatch.setattr(session_worker, "push_task_workspace", record_push)
        observed = _patch_pause_wait(monkeypatch, while_paused)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(4), on_query=on_query)
        await asyncio.wait_for(_run_worker(task), timeout=15)
        await asyncio.gather(*pending)
        await db_session.refresh(task)
        assert observed == [TaskStatus.PAUSED]
        assert task.status is TaskStatus.DONE
        assert worker_env.client.interrupted is True
        expected = ["шаг 0", "ручной промт"] if manual else ["шаг 0"]
        if resume:
            expected += (
                ([] if phase == "last_prompt" else ["шаг 1"]) if manual else ["шаг 0", "шаг 1"]
            )
        assert worker_env.client.queries == expected
        assert pushed == ([True] if resume else [])
