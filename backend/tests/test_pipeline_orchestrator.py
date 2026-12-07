import asyncio
import json
import shlex
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from claude_agent_sdk import (
    AssistantMessage,
    CLIConnectionError,
    CLINotFoundError,
    Message,
    PermissionResultDeny,
    ProcessError,
    TextBlock,
)
from claude_agent_sdk.types import AssistantMessageError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.models.enums import (
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    ScriptLanguage,
    TaskStatus,
    UserRole,
)
from db.models.env_vars import TaskEnvVariable
from db.models.logs import NodeLog
from db.models.pipelines import Node, Pipeline, TaskNode
from db.models.tasks import Task
from db.models.users import User
from services import pipeline_orchestrator
from services import task_nodes as task_nodes_module
from services.crypto import encrypt
from services.errors import ConflictError, ValidationError
from services.node_runs import SESSION_ERROR_MESSAGE
from services.nodes.dispatch import NodeExecutionOutcome, execute_node
from services.pipeline_orchestrator import (
    CheckpointDecision,
    StopGuard,
    compute_retry_delay_seconds,
    run_pipeline,
)
from services.plan_execution import implementation_prompt
from services.plan_mode import ActiveNodeContext, PlanDecisionOption, build_can_use_tool_callback
from services.task_control import TaskControlCommand, clear_task_control, request_task_control
from services.task_nodes import CustomNodeDraft, add_custom_task_node, set_task_node_enabled
from services.task_status import (
    first_unfinished_order_index,
    plan_accepted_in_run,
    transition_task_status,
)
from tests.factories import build_git_credential, set_execution_settings
from tests.fakes import (
    FakeClaudeAgentClient,
    make_assistant_error,
    make_result_message,
    patch_plan_mode_signals,
)
from tests.test_plan_mode import _TEST_TOOL_CONTEXT, _non_closing_session_factory, _plan_accepted

_GENEROUS_TIMEOUT_SECONDS = 30


async def _make_task_with_pipeline(db_session: AsyncSession) -> Task:
    await set_execution_settings(db_session, timeout_seconds=_GENEROUS_TIMEOUT_SECONDS)
    user = User(email=f"{uuid.uuid4()}@example.com", role=UserRole.USER)
    db_session.add(user)
    await db_session.flush()
    pipeline = Pipeline(name="p", is_archived=False, created_by=user.id)
    db_session.add(pipeline)
    await db_session.flush()
    task = Task(
        code=f"RR-{uuid.uuid4().hex[:5]}",
        title="t",
        description="d",
        created_by=user.id,
        pipeline_id=pipeline.id,
        status=TaskStatus.IN_PROGRESS,
    )
    db_session.add(task)
    await db_session.flush()
    return task


async def _add_node(
    db_session: AsyncSession,
    task: Task,
    *,
    order_index: int,
    is_enabled: bool = True,
    pause_after: bool = False,
    **node_kwargs: object,
) -> Node:
    defaults: dict[str, object] = {
        "pipeline_id": task.pipeline_id,
        "order_index": order_index,
        "name": f"node-{order_index}",
        "timeout_seconds": _GENEROUS_TIMEOUT_SECONDS,
        "max_retries": 3,
        "retry_base_delay_seconds": 0,
        "is_skipped": False,
        "is_library_item": False,
        "is_archived": False,
        "created_by": task.created_by,
    }
    defaults.update(node_kwargs)
    node = Node(**defaults)
    if any(
        field in node_kwargs
        for field in ("timeout_seconds", "max_retries", "retry_base_delay_seconds")
    ):
        await set_execution_settings(
            db_session,
            timeout_seconds=node.timeout_seconds,
            max_retries=node.max_retries,
            retry_base_delay_seconds=node.retry_base_delay_seconds,
        )
    db_session.add(node)
    await db_session.flush()
    db_session.add(
        TaskNode(
            task_id=task.id,
            node_id=node.id,
            order_index=order_index,
            is_enabled=is_enabled,
            pause_after=pause_after,
        ),
    )
    await db_session.flush()
    return node


async def _node_logs_for(db_session: AsyncSession, task_id: uuid.UUID) -> list[NodeLog]:
    stmt = (
        sa.select(NodeLog)
        .where(NodeLog.task_id == task_id)
        .order_by(NodeLog.started_at, NodeLog.id)
    )
    return list((await db_session.execute(stmt)).scalars().all())


def test_compute_retry_delay_seconds_grows_exponentially() -> None:
    assert compute_retry_delay_seconds(1, 5) == 5.0
    assert compute_retry_delay_seconds(2, 5) == 10.0
    assert compute_retry_delay_seconds(3, 5) == 20.0


async def test_run_pipeline_executes_nodes_in_order_and_threads_output(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="первый шаг",
    )
    await _add_node(
        db_session,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="используем: {{node.llm_output}}",
    )
    # Первый узел должен вернуть непустой текст, чтобы второй мог на него сослаться.
    fake = FakeClaudeAgentClient(
        messages_per_query=[
            [
                AssistantMessage(
                    content=[TextBlock(text="результат первого шага")],
                    model="claude",
                ),
                make_result_message(),
            ],
            [make_result_message()],
        ],
    )
    session = ClaudeCodeSession(client=fake)

    outcome = await run_pipeline(db_session, task=task, claude_session=session, repos_path=tmp_path)

    assert outcome.completed is True
    logs = await _node_logs_for(db_session, task.id)
    assert len(logs) == 2
    assert logs[0].status is NodeLogStatus.SUCCESS
    assert logs[1].rendered_prompt == "используем: результат первого шага"


async def test_run_pipeline_skips_disabled_nodes_without_node_log(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="шаг 1",
    )
    disabled_node = await _add_node(
        db_session,
        task,
        order_index=1,
        is_enabled=False,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="шаг 2 (отключён)",
    )
    await _add_node(
        db_session,
        task,
        order_index=2,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="шаг 3",
    )
    fake = FakeClaudeAgentClient(
        messages_per_query=[[make_result_message()], [make_result_message()]],
    )
    session = ClaudeCodeSession(client=fake)

    outcome = await run_pipeline(db_session, task=task, claude_session=session, repos_path=tmp_path)

    assert outcome.completed is True
    logs = await _node_logs_for(db_session, task.id)
    assert len(logs) == 2
    assert all(log.node_id != disabled_node.id for log in logs)


async def test_run_pipeline_retries_and_fails_after_exhausting_attempts(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    node = await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="ненадёжный шаг",
        max_retries=2,
        retry_base_delay_seconds=0,
    )
    await _add_node(
        db_session,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="никогда не выполнится",
    )
    # Старые значения ноды не должны влиять на системную политику.
    node.max_retries = 1
    node.retry_base_delay_seconds = 99
    fake = FakeClaudeAgentClient(
        messages_per_query=[
            [make_result_message(is_error=True)],
            [make_result_message(is_error=True)],
        ],
    )
    session = ClaudeCodeSession(client=fake)

    outcome = await run_pipeline(db_session, task=task, claude_session=session, repos_path=tmp_path)

    assert outcome.completed is False
    assert outcome.failed_order_index == 0
    logs = await _node_logs_for(db_session, task.id)
    assert len(logs) == 2
    assert [log.attempt_number for log in logs] == [1, 2]
    assert all(log.status is NodeLogStatus.FAILED for log in logs)
    assert len(fake.queries) == 2


async def test_run_pipeline_stops_at_clear_context_and_reports_order_index(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="шаг 1",
    )
    await _add_node(db_session, task, order_index=1, node_type=NodeType.CLEAR_CONTEXT)
    await _add_node(
        db_session,
        task,
        order_index=2,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="после очистки",
    )
    task.session_id = "sess-to-be-cleared"
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    outcome = await run_pipeline(db_session, task=task, claude_session=session, repos_path=tmp_path)

    assert outcome.completed is False
    assert outcome.context_cleared_at_order_index == 1
    assert fake.disconnected is True
    assert task.session_id is None
    assert task.context_cleared_at is not None
    logs = await _node_logs_for(db_session, task.id)
    # Первый шаг и сама clear_context (успешная запись нужна инварианту done);
    # шаг после очистки не выполнялся — пайплайн остановился.
    assert len(logs) == 2
    assert {log.status for log in logs} == {NodeLogStatus.SUCCESS}
    assert all(log.rendered_prompt != "после очистки" for log in logs)


async def test_run_pipeline_start_after_order_index_skips_earlier_nodes(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="уже выполнено",
    )
    await _add_node(
        db_session,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="продолжение",
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    outcome = await run_pipeline(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        start_after_order_index=0,
    )

    assert outcome.completed is True
    logs = await _node_logs_for(db_session, task.id)
    assert len(logs) == 1
    assert logs[0].rendered_prompt == "продолжение"


async def test_run_pipeline_executes_script_node_in_docker(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.SCRIPT,
        script_language=ScriptLanguage.PYTHON,
        script_content="print('из оркестратора')",
    )
    session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

    outcome = await run_pipeline(db_session, task=task, claude_session=session, repos_path=tmp_path)

    assert outcome.completed is True
    logs = await _node_logs_for(db_session, task.id)
    assert logs[0].script_exit_code == 0
    assert "из оркестратора" in (logs[0].script_stdout or "")


class TestScriptEnv:
    """Раздел 11.4: переменные задачи — в контейнер, токен GitLab API учётных данных — нет."""

    async def test_without_gitlab_token(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        db_session.add_all(
            [
                TaskEnvVariable(
                    task_id=task.id,
                    key="API_URL",
                    value_encrypted=encrypt("из задачи"),
                ),
            ],
        )
        # Токен GitLab API — в учётных данных Git, а не переменная окружения задачи.
        db_session.add(
            build_git_credential(
                gitlab_api_enabled=True,
                gitlab_api_token_encrypted=encrypt("glpat-secret"),
            ),
        )
        await db_session.flush()
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.SCRIPT,
            script_language=ScriptLanguage.PYTHON,
            script_content=(
                "import os\nprint(os.environ['API_URL'], 'glpat-secret' in str(os.environ))"
            ),
        )
        session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=session,
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        logs = await _node_logs_for(db_session, task.id)
        assert (logs[0].script_stdout or "").strip() == "из задачи False"


async def test_run_pipeline_executes_plan_prompt_node_with_active_node_context(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAN_PROMPT,
        prompt_template="составь план для {{task.code}}",
    )
    await _add_node(
        db_session,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="используем план: {{node.plan_text}}",
    )

    node_logs_snapshot: list[NodeLog] = []

    async def _accept_plan_for_current_node() -> None:
        # Симулирует callback разрешений SDK (раздел 9.6): к моменту вызова
        # query() оркестратор уже выставил context.node_log_id на ноду
        # plan_prompt (см. active_node_context ниже).
        if not context.plan_mode:
            return
        node_log = await db_session.get(NodeLog, context.node_log_id)
        assert node_log is not None
        node_log.pending_plan_text = "1. Шаг раз\n2. Шаг два"
        node_log.user_input_text = PlanDecisionOption.ACCEPT_AUTO
        node_log.status = NodeLogStatus.SUCCESS
        await db_session.commit()
        node_logs_snapshot.append(node_log)

    context = ActiveNodeContext()
    fake = FakeClaudeAgentClient(
        messages_per_query=[[make_result_message()] for _ in range(3)],
        on_query=_accept_plan_for_current_node,
    )
    session = ClaudeCodeSession(client=fake)

    outcome = await run_pipeline(
        db_session,
        task=task,
        claude_session=session,
        repos_path=tmp_path,
        active_node_context=context,
    )

    assert outcome.completed is True
    # Раздел 9.4: следующая нода идёт уже в режиме, выбранном при принятии.
    assert fake.permission_modes == ["plan", "acceptEdits"]
    logs = await _node_logs_for(db_session, task.id)
    assert logs[0].status is NodeLogStatus.SUCCESS
    assert logs[1].rendered_prompt == "используем план: 1. Шаг раз\n2. Шаг два"


async def test_run_pipeline_saves_session_id_after_first_turn(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="шаг",
    )
    assert task.session_id is None
    fake = FakeClaudeAgentClient(
        messages_per_query=[[make_result_message(session_id="sess-new")]],
    )

    await run_pipeline(
        db_session,
        task=task,
        claude_session=ClaudeCodeSession(client=fake),
        repos_path=tmp_path,
    )

    # Раздел 6.1: без сохранённого session_id перезапуск не смог бы продолжить сессию.
    await db_session.refresh(task)
    assert task.session_id == "sess-new"


@pytest.mark.parametrize("decision", [CheckpointDecision.STOP, CheckpointDecision.FAIL])
async def test_checkpoint_runs_before_each_enabled_node_and_can_stop(
    db_session: AsyncSession,
    tmp_path: Path,
    decision: CheckpointDecision,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session, task, order_index=0, node_type=NodeType.PLAIN_PROMPT, prompt_template="шаг 0"
    )
    await _add_node(
        db_session,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="отключён",
        is_enabled=False,
    )
    await _add_node(
        db_session, task, order_index=2, node_type=NodeType.PLAIN_PROMPT, prompt_template="шаг 2"
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    seen: list[int] = []

    async def checkpoint(order_index: int) -> CheckpointDecision:
        seen.append(order_index)
        return decision if order_index == 2 else CheckpointDecision.CONTINUE

    outcome = await run_pipeline(
        db_session,
        task=task,
        claude_session=ClaudeCodeSession(client=fake),
        repos_path=tmp_path,
        checkpoint=checkpoint,
    )

    assert seen == [0, 2]
    assert fake.queries == ["шаг 0"]
    assert outcome.stopped is (decision is CheckpointDecision.STOP)
    assert outcome.completed is False
    assert outcome.failed_order_index == 2


class TestCompositionChangedWhileRunning:
    """Раздел 13.2: состав ещё не начатых нод меняют, пока задача идёт."""

    @staticmethod
    async def _three_nodes(
        db_session: AsyncSession,
        *,
        disabled: tuple[int, ...] = (),
    ) -> tuple[Task, list[Node]]:
        task = await _make_task_with_pipeline(db_session)
        nodes = [
            await _add_node(
                db_session,
                task,
                order_index=index,
                is_enabled=index not in disabled,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template=f"шаг {index}",
            )
            for index in range(3)
        ]
        return task, nodes

    async def test_node_disabled_before_it_starts_is_skipped(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task, _ = await self._three_nodes(db_session)
        task_nodes = list((await db_session.execute(sa.select(TaskNode))).scalars().all())
        by_index = {task_node.order_index: task_node for task_node in task_nodes}
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 2)
        seen: list[int] = []

        async def checkpoint(order_index: int) -> CheckpointDecision:
            seen.append(order_index)
            if order_index == 1 and seen.count(1) == 1:
                # Пока ждали очередь запросов, ноду 1 отключили.
                await set_task_node_enabled(
                    db_session,
                    task=task,
                    task_node_id=by_index[1].id,
                    is_enabled=False,
                )
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            checkpoint=checkpoint,
        )

        assert outcome.completed is True
        assert fake.queries == ["шаг 0", "шаг 2"]
        assert seen == [0, 1, 2]

    async def test_disabled_before_run_skipped(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Без паузы и очереди состав всё равно перечитывается прямо перед нодой."""
        task, _ = await self._three_nodes(db_session)
        by_index = {
            task_node.order_index: task_node
            for task_node in (await db_session.execute(sa.select(TaskNode))).scalars().all()
        }
        real_load = task_nodes_module.load_task_node_rows
        calls = {"count": 0}

        async def load_and_disable_on_recheck(*args: Any, **kwargs: Any) -> Any:
            calls["count"] += 1
            if calls["count"] == 2:
                # Второе чтение — повторная проверка перед нодой 0: её как раз отключили.
                await set_task_node_enabled(
                    db_session,
                    task=task,
                    task_node_id=by_index[0].id,
                    is_enabled=False,
                )
            return await real_load(*args, **kwargs)

        monkeypatch.setattr(
            pipeline_orchestrator, "load_task_node_rows", load_and_disable_on_recheck
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 2)

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        assert fake.queries == ["шаг 1", "шаг 2"]

    async def test_started_node_is_claimed_and_locked(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        """Выбранная нода занята ещё до записи `node_logs`: правка состава её не меняет."""
        task, _ = await self._three_nodes(db_session)
        by_index = {
            task_node.order_index: task_node
            for task_node in (await db_session.execute(sa.select(TaskNode))).scalars().all()
        }
        claims: list[int | None] = []
        refused: list[bool] = []

        async def on_query() -> None:
            await db_session.refresh(task)
            claims.append(task.claimed_order_index)
            if len(claims) == 1:
                with pytest.raises(ConflictError):
                    await set_task_node_enabled(
                        db_session,
                        task=task,
                        task_node_id=by_index[0].id,
                        is_enabled=False,
                    )
                refused.append(True)

        fake = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()]] * 3,
            on_query=on_query,
        )

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        assert claims == [0, 1, 2]
        assert refused == [True]

    async def test_node_enabled_later_runs(self, db_session: AsyncSession, tmp_path: Path) -> None:
        task, nodes = await self._three_nodes(db_session, disabled=(2,))
        late = (
            await db_session.execute(sa.select(TaskNode).where(TaskNode.node_id == nodes[2].id))
        ).scalar_one()
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 3)

        async def checkpoint(order_index: int) -> CheckpointDecision:
            if order_index == 1:
                await set_task_node_enabled(
                    db_session,
                    task=task,
                    task_node_id=late.id,
                    is_enabled=True,
                )
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            checkpoint=checkpoint,
        )

        assert outcome.completed is True
        assert fake.queries == ["шаг 0", "шаг 1", "шаг 2"]

    async def test_custom_prompt_runs_in_place(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task, nodes = await self._three_nodes(db_session)
        first = (
            await db_session.execute(sa.select(TaskNode).where(TaskNode.node_id == nodes[0].id))
        ).scalar_one()
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 4)
        seen: list[int] = []

        async def checkpoint(order_index: int) -> CheckpointDecision:
            seen.append(order_index)
            if order_index == 1 and seen.count(1) == 1:
                # Нода 0 уже выполнена: свой промт встаёт сразу за ней, остальные сдвигаются.
                await add_custom_task_node(
                    db_session,
                    task=task,
                    after_task_node_id=first.id,
                    draft=CustomNodeDraft(
                        name="Свой",
                        node_type=NodeType.PLAIN_PROMPT,
                        prompt_template="свой промт",
                    ),
                )
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            checkpoint=checkpoint,
        )

        assert outcome.completed is True
        # Ни одна нода не потеряна и не выполнена дважды, свой промт — на своём месте.
        assert fake.queries == ["шаг 0", "свой промт", "шаг 1", "шаг 2"]
        logs = await _node_logs_for(db_session, task.id)
        assert [log.status for log in logs] == [NodeLogStatus.SUCCESS] * 4

    async def test_all_disabled_completes_run(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task, _ = await self._three_nodes(db_session)
        task_nodes = list((await db_session.execute(sa.select(TaskNode))).scalars().all())
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])

        async def checkpoint(order_index: int) -> CheckpointDecision:
            if order_index == 1:
                for task_node in task_nodes:
                    if task_node.order_index > 0:
                        await set_task_node_enabled(
                            db_session,
                            task=task,
                            task_node_id=task_node.id,
                            is_enabled=False,
                        )
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            checkpoint=checkpoint,
        )

        assert outcome.completed is True
        assert fake.queries == ["шаг 0"]


async def test_stop_during_node_marks_it_stopped_without_retry(
    db_session: AsyncSession,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    task = await _make_task_with_pipeline(db_session)
    await _add_node(
        db_session,
        task,
        order_index=0,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="долгий шаг",
        max_retries=3,
    )
    await _add_node(
        db_session,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="не дойдёт",
    )
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    fake.message_delay_seconds = 30

    async def press_stop() -> None:
        await asyncio.sleep(0.3)
        await request_task_control(redis_client, task.id, TaskControlCommand.STOP)
        # Хвост прерванного хода CLI присылает сразу после interrupt().
        fake.message_delay_seconds = 0

    presser = asyncio.ensure_future(press_stop())
    outcome = await asyncio.wait_for(
        run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            stop_guard=StopGuard(redis_client=redis_client, task_id=task.id),
        ),
        timeout=10,
    )
    await presser

    assert outcome.stopped is True
    assert outcome.failed_order_index == 0
    assert fake.queries == ["долгий шаг"]
    assert fake.interrupted is True
    logs = await _node_logs_for(db_session, task.id)
    assert [log.status for log in logs] == [NodeLogStatus.STOPPED]


class TestPlanContinuation:
    @pytest.mark.parametrize("auto_accept", [False, True])
    @pytest.mark.parametrize("accepted_before_stop", [False, True])
    async def test_resume_second_plan(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        auto_accept: bool,
        accepted_before_stop: bool,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        task.auto_accept_plan = auto_accept
        for index, (kind, prompt) in enumerate(
            [
                (NodeType.PLAN_PROMPT, "Plan A"),
                (NodeType.PLAIN_PROMPT, "Implement A: {{node.plan_text}}"),
                (NodeType.PLAN_PROMPT, "Plan B"),
                (NodeType.PLAIN_PROMPT, "Implement B: {{node.plan_text}}"),
            ]
        ):
            await _add_node(
                db_session, task, order_index=index, node_type=kind, prompt_template=prompt
            )
        context = ActiveNodeContext()
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=5,
        )
        approvals: list[str] = []

        async def approve_manually(**_kwargs: object) -> bool:
            assert not auto_accept
            log = await db_session.get(NodeLog, context.node_log_id)
            assert log is not None and log.pending_plan_text is not None
            approvals.append(log.pending_plan_text)
            log.user_input_text = PlanDecisionOption.ACCEPT_AUTO
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, approve_manually)

        async def submit_plan(letter: str) -> None:
            assert _plan_accepted(
                await callback("ExitPlanMode", {"plan": letter}, _TEST_TOOL_CONTEXT)
            )

        async def first_turn() -> None:
            prompt = first_cli.queries[-1]
            if prompt == "Plan A":
                await submit_plan("A")
            elif prompt == "Plan B":
                # Новый этап уже начался: принятие A больше не действует.
                assert not await plan_accepted_in_run(db_session, task.id)
                if accepted_before_stop:
                    await submit_plan("B")
                await request_task_control(redis_client, task.id, TaskControlCommand.STOP)
                await asyncio.Future()

        first_cli = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()] for _ in range(4)], on_query=first_turn
        )
        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=first_cli),
            repos_path=tmp_path,
            active_node_context=context,
            stop_guard=StopGuard(redis_client=redis_client, task_id=task.id),
        )

        assert outcome.stopped
        assert first_cli.queries == [
            "Plan A",
            implementation_prompt("A"),
            "Implement A: A",
            "Plan B",
        ]
        assert await plan_accepted_in_run(db_session, task.id) is accepted_before_stop
        resume_at = await first_unfinished_order_index(db_session, task.id)
        assert resume_at == 2
        assert outcome.failed_order_index == resume_at
        await clear_task_control(redis_client, task.id)

        async def resumed_turn() -> None:
            if context.plan_mode:
                await submit_plan("B")

        resumed_cli = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()] for _ in range(3)], on_query=resumed_turn
        )
        resumed = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=resumed_cli),
            repos_path=tmp_path,
            active_node_context=context,
            start_after_order_index=resume_at - 1,
        )
        assert resumed.completed
        assert resumed_cli.queries == (
            [implementation_prompt("B"), "Implement B: B"]
            if accepted_before_stop
            else ["Plan B", implementation_prompt("B"), "Implement B: B"]
        )
        assert approvals == ([] if auto_accept else ["A", "B"])


class TestFailureKinds:
    """Раздел 17.3: временный сбой повторяется, постоянный — нет."""

    async def _task_with_node(self, db_session: AsyncSession, *, max_retries: int = 3) -> Task:
        task = await _make_task_with_pipeline(db_session)
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="шаг",
            max_retries=max_retries,
            retry_base_delay_seconds=0,
        )
        return task

    @pytest.mark.parametrize(
        ("assistant_error", "expected_attempts"),
        [
            ("authentication_failed", 1),
            ("billing_error", 1),
            ("rate_limit", 3),
            ("server_error", 3),
        ],
    )
    async def test_assistant_error(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        assistant_error: AssistantMessageError,
        expected_attempts: int,
    ) -> None:
        task = await self._task_with_node(db_session)
        failing_turn: list[Message] = [
            make_assistant_error(assistant_error),
            make_result_message(is_error=True),
        ]
        fake = FakeClaudeAgentClient(messages_per_query=[failing_turn] * 3)

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is False
        assert len(fake.queries) == expected_attempts
        logs = await _node_logs_for(db_session, task.id)
        assert [log.status for log in logs] == [NodeLogStatus.FAILED] * expected_attempts

    async def test_crash_recovered(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task_with_node(db_session)
        crashed = FakeClaudeAgentClient(
            messages_per_query=[],
            failures_per_query={0: ProcessError("CLI упал", exit_code=1)},
        )
        replacement = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        session = ClaudeCodeSession(client=crashed)
        recoveries: list[str] = []

        async def recover() -> None:
            recoveries.append("recovered")
            await session.replace_client(replacement)

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=session,
            repos_path=tmp_path,
            recover_session=recover,
        )

        assert outcome.completed is True
        assert recoveries == ["recovered"]
        assert replacement.connected is True
        logs = await _node_logs_for(db_session, task.id)
        assert [log.status for log in logs] == [NodeLogStatus.FAILED, NodeLogStatus.SUCCESS]

    async def test_crash_keeps_partial_reply(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Раздел 6.4: полученная до падения CLI часть ответа остаётся в истории;
        раздел 17.2: сам сбой записан в `app_logs`, а в ленте — без подробностей.
        """
        logged: list[tuple[object, object]] = []

        async def record(**kwargs: object) -> None:
            logged.append((kwargs["task_id"], kwargs["message"]))

        monkeypatch.setattr("services.nodes.dispatch.write_app_log", record)
        task = await self._task_with_node(db_session)
        crashed = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text="начало ответа")], model="claude"),
                    make_result_message(),
                ],
            ],
            failures_mid_turn={0: ProcessError("CLI упал", exit_code=1)},
        )
        replacement = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        session = ClaudeCodeSession(client=crashed)

        async def recover() -> None:
            await session.replace_client(replacement)

        await run_pipeline(
            db_session,
            task=task,
            claude_session=session,
            repos_path=tmp_path,
            recover_session=recover,
        )

        logs = await _node_logs_for(db_session, task.id)
        assert [(log.status, log.llm_output_text, log.error_message) for log in logs] == [
            (NodeLogStatus.FAILED, "начало ответа", SESSION_ERROR_MESSAGE),
            (NodeLogStatus.SUCCESS, "", None),
        ]
        [(logged_task_id, logged_message)] = logged
        assert logged_task_id == task.id
        assert "CLI упал" in str(logged_message)
        assert logs[0].error_message == (
            "Сбой сессии агента — подробности в журнале ошибок у администратора"
        )

    async def test_missing_cli_is_not_retried(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task_with_node(db_session)
        fake = FakeClaudeAgentClient(
            messages_per_query=[],
            failures_per_query={0: CLINotFoundError("claude не найден")},
        )

        async def recover() -> None:
            pytest.fail("постоянный сбой не должен переподключать сессию")

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            recover_session=recover,
        )

        assert outcome.completed is False
        assert len(fake.queries) == 1

    async def test_crash_without_recovery_fails_node(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task_with_node(db_session)
        fake = FakeClaudeAgentClient(
            messages_per_query=[],
            failures_per_query={0: ProcessError("CLI упал", exit_code=1)},
        )

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is False
        assert len(fake.queries) == 1

    async def test_failed_recovery_propagates(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task_with_node(db_session)
        fake = FakeClaudeAgentClient(
            messages_per_query=[],
            failures_per_query={0: ProcessError("CLI упал", exit_code=1)},
        )

        async def recover() -> None:
            message = "не удалось поднять процесс"
            raise CLIConnectionError(message)

        with pytest.raises(CLIConnectionError):
            await run_pipeline(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                recover_session=recover,
            )


class TestNodeOutputOnRetry:
    """
    Раздел 5: `{{node.llm_output}}` — ответ предыдущей ноды пайплайна, а не
    обрывок упавшей попытки этой же ноды.
    """

    async def test_retry_gets_previous_node_output(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="первый шаг",
        )
        await _add_node(
            db_session,
            task,
            order_index=1,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="используем: {{node.llm_output}}",
        )
        first = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text="ответ A")], model="claude"),
                    make_result_message(),
                ],
                [
                    AssistantMessage(content=[TextBlock(text="обрывок B")], model="claude"),
                    make_result_message(),
                ],
            ],
            failures_mid_turn={1: ProcessError("CLI упал", exit_code=1)},
        )
        replacement = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        session = ClaudeCodeSession(client=first)

        async def recover() -> None:
            await session.replace_client(replacement)

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=session,
            repos_path=tmp_path,
            recover_session=recover,
        )

        assert outcome.completed is True
        logs = await _node_logs_for(db_session, task.id)
        assert [(log.status, log.rendered_prompt) for log in logs] == [
            (NodeLogStatus.SUCCESS, "первый шаг"),
            (NodeLogStatus.FAILED, "используем: ответ A"),
            (NodeLogStatus.SUCCESS, "используем: ответ A"),
        ]


class TestPauseAfterNode:
    """Раздел 13.1: после успешной ноды с отметкой «пауза после» — пауза."""

    async def _task(
        self,
        db_session: AsyncSession,
        flags: list[tuple[bool, bool]],
    ) -> Task:
        """``flags`` — (включена, пауза после) для нод 0, 1, …"""
        task = await _make_task_with_pipeline(db_session)
        for order_index, (is_enabled, pause_after) in enumerate(flags):
            await _add_node(
                db_session,
                task,
                order_index=order_index,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template=f"шаг {order_index}",
                is_enabled=is_enabled,
                pause_after=pause_after,
            )
        return task

    async def test_pauses_after_flagged_nodes(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task(db_session, [(True, True), (True, False), (True, True)])
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 3)
        paused_after: list[int] = []

        async def pause() -> CheckpointDecision:
            paused_after.append(len(fake.queries))
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            pause_after_node=pause,
        )

        assert paused_after == [1, 3]
        assert outcome.completed is True

    async def test_flag_on_clear_context_ignored(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.CLEAR_CONTEXT,
            pause_after=True,
        )
        fake = FakeClaudeAgentClient(messages_per_query=[])
        paused: list[bool] = []

        async def pause() -> CheckpointDecision:
            paused.append(True)
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            pause_after_node=pause,
        )

        assert outcome.context_cleared_at_order_index == 0
        assert paused == []

    async def test_no_pause_after_failed_or_disabled(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task(db_session, [(False, True), (True, True)])
        failing_turn: list[Message] = [
            make_assistant_error("authentication_failed"),
            make_result_message(is_error=True),
        ]
        fake = FakeClaudeAgentClient(messages_per_query=[failing_turn])
        paused: list[bool] = []

        async def pause() -> CheckpointDecision:
            paused.append(True)
            return CheckpointDecision.CONTINUE

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            pause_after_node=pause,
        )

        assert paused == []
        assert outcome.failed_order_index == 1

    @pytest.mark.parametrize(
        ("flags", "resume_at"),
        [
            # Отключённая следующая нода — тоже точка перезапуска: туда
            # можно вставить свой промт (раздел 13.2).
            ([(True, True), (False, False), (True, False)], 1),
            ([(True, False), (True, False), (True, True)], 3),
        ],
        ids=["next_node", "after_last_node"],
    )
    async def test_stop_on_pause(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        flags: list[tuple[bool, bool]],
        resume_at: int,
    ) -> None:
        task = await self._task(db_session, flags)
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 3)

        async def stop() -> CheckpointDecision:
            return CheckpointDecision.STOP

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            pause_after_node=stop,
        )

        assert (outcome.completed, outcome.stopped) == (False, True)
        assert outcome.failed_order_index == resume_at

    async def test_flag_set_during_node(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await self._task(db_session, [(True, False), (True, False)])

        async def user_sets_flag() -> None:
            # Отметку ставит API в своей транзакции — объект оркестратора о ней не знает.
            await db_session.execute(
                sa.update(TaskNode)
                .where(TaskNode.task_id == task.id, TaskNode.order_index == 0)
                .values(pause_after=True)
                .execution_options(synchronize_session=False),
            )

        fake = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()]] * 2,
            on_query=user_sets_flag,
        )
        paused_after: list[int] = []

        async def pause() -> CheckpointDecision:
            paused_after.append(len(fake.queries))
            return CheckpointDecision.CONTINUE

        await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            pause_after_node=pause,
        )

        assert paused_after == [1]


class TestCustomTaskNode:
    """Раздел 13.1: своя нода задачи выполняется как нода пайплайна на своём месте."""

    async def _task_with_custom_node(self, db_session: AsyncSession) -> tuple[Task, Node]:
        task = await _make_task_with_pipeline(db_session)
        prompts = ["шаг 0", "уточни: {{node.llm_output}}", "шаг 1: {{node.llm_output}}"]
        nodes = [
            await _add_node(
                db_session,
                task,
                order_index=order_index,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template=prompt,
            )
            for order_index, prompt in enumerate(prompts)
        ]
        custom = nodes[1]
        custom.pipeline_id, custom.task_id = None, task.id
        await db_session.flush()
        return task, custom

    async def test_runs_between_pipeline_nodes(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task, custom = await self._task_with_custom_node(db_session)
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text=text)], model="claude"),
                    make_result_message(),
                ]
                for text in ("ответ 0", "ответ свой", "ответ 1")
            ],
        )

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        assert fake.queries == ["шаг 0", "уточни: ответ 0", "шаг 1: ответ свой"]
        logs = await _node_logs_for(db_session, task.id)
        assert [log.node_id for log in logs][1] == custom.id

    async def test_done_requires_custom_node_success(self, db_session: AsyncSession) -> None:
        task, custom = await self._task_with_custom_node(db_session)
        stmt = sa.select(TaskNode.node_id).where(TaskNode.task_id == task.id)
        for node_id in await db_session.scalars(stmt):
            if node_id != custom.id:
                db_session.add(
                    NodeLog(
                        task_id=task.id,
                        node_id=node_id,
                        trigger_type=NodeLogTriggerType.PIPELINE,
                        status=NodeLogStatus.SUCCESS,
                    ),
                )
        task.status = TaskStatus.IN_PROGRESS
        await db_session.flush()

        with pytest.raises(ValidationError):
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.DONE,
            )


class TestExecutionSettings:
    async def test_existing_nodes_use_fresh_system_timeout(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        for index in range(2):
            node = await _add_node(
                db_session,
                task,
                order_index=index,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template="p",
            )
            node.timeout_seconds = 1
        await set_execution_settings(db_session, timeout_seconds=31)
        seen: list[int] = []
        execute = execute_node

        async def record(node: Node, **kwargs: Any) -> NodeExecutionOutcome:
            seen.append(kwargs["timeout_seconds"])
            return await execute(node, **kwargs)

        async def checkpoint(index: int) -> CheckpointDecision:
            if index == 1:
                await set_execution_settings(db_session, timeout_seconds=17)
            return CheckpointDecision.CONTINUE

        monkeypatch.setattr(pipeline_orchestrator, "execute_node", record)
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]] * 2)
        result = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            checkpoint=checkpoint,
        )

        assert result.completed
        assert seen == [31, 17]


class TestLibraryLink:
    """Раздел 7.6: нода выполняет текущую версию промта библиотеки со своими аргументами."""

    @pytest.mark.parametrize("from_library", [False, True])
    @pytest.mark.parametrize("pause_after", [False, True])
    @pytest.mark.parametrize("auto_accept", [False, True])
    @pytest.mark.parametrize("sdk_failure", [False, True])
    @pytest.mark.parametrize("toggle_pause", [False, True])
    @pytest.mark.parametrize("stop_on_pause", [False, True])
    async def test_plan_approval_and_next_node(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        from_library: bool,
        pause_after: bool,
        auto_accept: bool,
        sdk_failure: bool,
        toggle_pause: bool,
        stop_on_pause: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        task.auto_accept_plan = not auto_accept
        source = await self._library_item(
            db_session,
            task,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="Plan for $1",
        )
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.PLAN_PROMPT,
            library_node_id=source.id if from_library else None,
            library_arguments="{{task.code}}" if from_library else None,
            prompt_template=None if from_library else "Plan for {{task.code}}",
            pause_after=pause_after,
        )
        await _add_node(
            db_session,
            task,
            order_index=1,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="Implement {{node.plan_text}}",
        )
        context = ActiveNodeContext()
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=5,
        )
        reviewed = asyncio.Event()

        async def accept_manually(**_kwargs: object) -> bool:
            assert not auto_accept
            log = await db_session.get(NodeLog, context.node_log_id)
            assert log is not None and log.status is NodeLogStatus.AWAITING_DECISION
            await db_session.refresh(task)
            assert task.status is TaskStatus.PLAN_REVIEW
            assert len(fake.queries) == 1
            reviewed.set()
            log.user_input_text = PlanDecisionOption.ACCEPT_AUTO
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, accept_manually)

        async def agent_turn() -> None:
            if not context.plan_mode and len(fake.queries) == 2 and toggle_pause:
                await db_session.execute(
                    sa.update(TaskNode)
                    .where(TaskNode.task_id == task.id, TaskNode.order_index == 0)
                    .values(pause_after=not pause_after)
                    .execution_options(synchronize_session=False),
                )
                await db_session.commit()
            if context.plan_mode:
                task.auto_accept_plan = auto_accept
                await db_session.flush()
                result = await callback(
                    "ExitPlanMode", {"plan": "1. Add validation"}, _TEST_TOOL_CONTEXT
                )
                assert _plan_accepted(result)
                assert isinstance(result, PermissionResultDeny)
                assert result.interrupt is True

        paused_after: list[int] = []

        async def pause() -> CheckpointDecision:
            paused_after.append(len(fake.queries))
            logs = await _node_logs_for(db_session, task.id)
            assert logs[-1].plan_execution is not None
            assert logs[-1].plan_execution["phase"] == "complete"
            return CheckpointDecision.STOP if stop_on_pause else CheckpointDecision.CONTINUE

        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    make_result_message(
                        is_error=True, terminal_reason=None if sdk_failure else "aborted_tools"
                    )
                ],
                [make_result_message()],
                [make_result_message()],
            ],
            on_query=agent_turn,
        )
        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            active_node_context=context,
            pause_after_node=pause,
        )
        assert reviewed.is_set() == (not auto_accept)
        should_pause = pause_after != toggle_pause
        assert paused_after == ([2] if should_pause else [])
        if should_pause and stop_on_pause:
            assert outcome.stopped
            assert not outcome.completed
            assert outcome.failed_order_index == 1
            assert len(fake.queries) == 2
            outcome = await run_pipeline(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                active_node_context=context,
                start_after_order_index=outcome.failed_order_index - 1,
                pause_after_node=pause,
            )
            assert paused_after == [2]
        assert outcome.completed
        assert fake.permission_modes == ["plan", "acceptEdits"]
        assert fake.queries == [
            f"Plan for {task.code}",
            implementation_prompt("1. Add validation"),
            "Implement 1. Add validation",
        ]
        logs = await _node_logs_for(db_session, task.id)
        assert [log.status for log in logs] == (
            [NodeLogStatus.FAILED, NodeLogStatus.SUCCESS, NodeLogStatus.SUCCESS]
            if sdk_failure
            else [NodeLogStatus.SUCCESS, NodeLogStatus.SUCCESS]
        )

    async def _library_item(self, db_session: AsyncSession, task: Task, **fields: object) -> Node:
        node = Node(
            created_by=task.created_by,
            name="Ревью",
            description="d",
            is_library_item=True,
            revision=3,
            **fields,
        )
        db_session.add(node)
        await db_session.flush()
        return node

    @pytest.mark.parametrize("placeholder", ["$1", "$ARGUMENTS[1]", "$ARGUMENTS"])
    async def test_task_code_argument(
        self, db_session: AsyncSession, tmp_path: Path, placeholder: str
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        source = await self._library_item(
            db_session,
            task,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="https://example.atlassian.net/browse/" + placeholder,
        )
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.PLAIN_PROMPT,
            library_node_id=source.id,
            library_arguments="{{ task.code }}",
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        assert fake.queries == [f"https://example.atlassian.net/browse/{task.code}"]
        assert (await _node_logs_for(db_session, task.id))[0].rendered_prompt == fake.queries[0]

    @pytest.mark.parametrize(
        "title",
        [
            'Название с "кавычками" и пробелами',
            "$(touch /tmp/should-not-run) ' \\ \n next",
            "{{env.SECRET}} $ARGUMENTS[1] {{task.code}}",
            "",
        ],
    )
    async def test_task_value_stays_one_literal_argument(
        self, db_session: AsyncSession, tmp_path: Path, title: str
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        task.title = title
        source = await self._library_item(
            db_session,
            task,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="Первый: $1; второй: $2",
        )
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.PLAIN_PROMPT,
            library_node_id=source.id,
            library_arguments='"{{task.title}}" tail',
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        assert fake.queries == [f"Первый: {title}; второй: tail"]

    async def test_prompt_uses_current_text_and_arguments(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        source = await self._library_item(
            db_session,
            task,
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="старый текст",
            guide_url="https://wiki.example.com/g",
        )
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.PLAIN_PROMPT,
            library_node_id=source.id,
            library_arguments="'модуль оплаты'",
        )
        # Правка в библиотеке мимо карты объектов сессии — как из другого запроса.
        await db_session.execute(
            sa.update(Node)
            .where(Node.id == source.id)
            .values(prompt_template="Проверь $1 по {{node.guide_url}}", revision=4)
            .execution_options(synchronize_session=False),
        )
        session = ClaudeCodeSession(
            client=FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        )

        outcome = await run_pipeline(
            db_session, task=task, claude_session=session, repos_path=tmp_path
        )

        assert outcome.completed is True
        logs = await _node_logs_for(db_session, task.id)
        assert (logs[0].rendered_prompt, logs[0].command_revision) == (
            "Проверь модуль оплаты по https://wiki.example.com/g",
            4,
        )

    @pytest.mark.parametrize(
        ("arguments", "sent"),
        [
            ("--fast 'модуль оплаты'", "/review src --fast 'модуль оплаты'"),
            (None, "/review src"),
            ("{{task.code}}", None),
        ],
        ids=["с-аргументами", "без-аргументов", "подстановка-кода"],
    )
    async def test_slash_command_gets_arguments(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        arguments: str | None,
        sent: str | None,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        source = await self._library_item(
            db_session,
            task,
            node_type=NodeType.SLASH_COMMAND,
            command_invocation="/review src",
        )
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.SLASH_COMMAND,
            library_node_id=source.id,
            library_arguments=arguments,
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
        )

        assert outcome.completed is True
        assert fake.queries == [sent or f"/review src {task.code}"]

    @pytest.mark.parametrize("arguments", ["'a b' c", "{{task.title}} {{task.code}}"])
    async def test_script_gets_arguments(
        self, db_session: AsyncSession, tmp_path: Path, arguments: str
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        task.title = 'Название с "кавычками" и \\ слэшем'
        source = await self._library_item(
            db_session,
            task,
            node_type=NodeType.SCRIPT,
            script_language=ScriptLanguage.PYTHON,
            script_content=(
                "import json, os, sys\n"
                "print(json.dumps([sys.argv[1:], os.environ['TRACKER_COMMAND_ARGUMENTS']]))"
            ),
        )
        await _add_node(
            db_session,
            task,
            order_index=0,
            node_type=NodeType.SCRIPT,
            library_node_id=source.id,
            library_arguments=arguments,
        )
        session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

        outcome = await run_pipeline(
            db_session, task=task, claude_session=session, repos_path=tmp_path
        )

        assert outcome.completed is True
        logs = await _node_logs_for(db_session, task.id)
        expected = ["a b", "c"] if arguments == "'a b' c" else [task.title, task.code]
        positional, raw = json.loads(logs[0].script_stdout or "")
        assert positional == shlex.split(raw) == expected
        if arguments == "'a b' c":
            assert raw == arguments
