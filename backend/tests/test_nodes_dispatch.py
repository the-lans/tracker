import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from clients.claude_agent import UserWaitClock
from db.models.enums import (
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    PermissionMode,
    ReasoningEffort,
    ScriptLanguage,
    TaskStatus,
    UserRole,
)
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.tasks import Task
from db.models.users import User
from services.nodes import dispatch
from services.nodes.dispatch import (
    NodeExecutionOutcome,
    execute_llm_node,
    execute_llm_node_with_timeout,
    execute_node,
    execute_plan_prompt_node,
    execute_script_node,
    record_sdk_failure,
    resolve_node_prompt,
)
from services.nodes.script import ScriptExecutionResult
from tests.factories import make_pipeline, make_task, make_user
from tests.fakes import (
    FAKE_ROUTE,
    FakeClaudeAgentClient,
    FakeTurnRouter,
    make_assistant_error,
    make_result_message,
)

_GENEROUS_TIMEOUT_SECONDS = 30


async def _make_task(db_session: AsyncSession) -> Task:
    user = await make_user(db_session)
    pipeline = await make_pipeline(db_session, created_by=user.id)
    return await make_task(
        db_session,
        created_by=user.id,
        pipeline_id=pipeline.id,
        status=TaskStatus.IN_PROGRESS,
    )


async def test_resolve_node_prompt_renders_plain_prompt_template(db_session: AsyncSession) -> None:
    task = await _make_task(db_session)
    node = Node(
        created_by=task.created_by,
        pipeline_id=task.pipeline_id,
        order_index=0,
        name="n",
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="Задача {{task.code}}",
        is_library_item=False,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()

    prompt = await resolve_node_prompt(db_session, node=node, task=task)

    assert prompt.text == f"Задача {task.code}"


async def test_resolve_node_prompt_expands_only_native_arguments(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session)
    literal_invocation = "/review {{task.code}} $ARGUMENTS"
    node = Node(
        created_by=task.created_by,
        pipeline_id=task.pipeline_id,
        order_index=0,
        name="n",
        node_type=NodeType.SLASH_COMMAND,
        command_invocation=literal_invocation,
        is_library_item=False,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()

    prompt = await resolve_node_prompt(db_session, node=node, task=task)

    # Позиционные маркеры в нативной команде не интерпретируются.
    assert prompt.text == prompt.display == f"/review {task.code} '$ARGUMENTS'"


async def test_resolve_node_prompt_raises_when_slash_command_missing_invocation(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session)
    node = Node(
        created_by=task.created_by,
        pipeline_id=task.pipeline_id,
        order_index=0,
        name="n",
        node_type=NodeType.SLASH_COMMAND,
        is_library_item=False,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()

    with pytest.raises(ValueError, match="command_invocation"):
        await resolve_node_prompt(db_session, node=node, task=task)


async def test_resolve_node_prompt_raises_when_plain_prompt_missing_template(
    db_session: AsyncSession,
) -> None:
    task = await _make_task(db_session)
    node = Node(
        created_by=task.created_by,
        pipeline_id=task.pipeline_id,
        order_index=0,
        name="n",
        node_type=NodeType.PLAIN_PROMPT,
        is_library_item=False,
        is_archived=False,
    )
    db_session.add(node)
    await db_session.flush()

    with pytest.raises(ValueError, match="prompt_template"):
        await resolve_node_prompt(db_session, node=node, task=task)


async def test_execute_llm_node_returns_success_outcome() -> None:
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_llm_node(session, "hi")

    assert outcome.success is True
    assert outcome.llm_output_text == ""


async def test_execute_llm_node_returns_failure_outcome_on_error_result() -> None:
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message(is_error=True)]])
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_llm_node(session, "hi")

    assert outcome.success is False
    assert outcome.error_message is not None


async def test_execute_llm_node_with_timeout_succeeds_within_budget() -> None:
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_llm_node_with_timeout(
        session,
        "hi",
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
    )

    assert outcome.success is True


async def test_execute_llm_node_with_timeout_interrupts_and_fails_on_timeout() -> None:
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.001)

    assert outcome.success is False
    assert outcome.error_message == "Превышен таймаут выполнения (ответ модели не начался)"
    assert fake.interrupted is True


async def test_execute_script_node_returns_success_outcome(tmp_path: Path) -> None:
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.SCRIPT,
        script_language=ScriptLanguage.PYTHON,
        script_content="print('ok')",
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=True,
        is_archived=False,
    )

    outcome = await execute_script_node(
        node, repos_path=tmp_path, timeout_seconds=_GENEROUS_TIMEOUT_SECONDS
    )

    assert outcome.success is True
    assert outcome.script_exit_code == 0
    assert "ok" in (outcome.script_stdout or "")


async def test_execute_script_node_returns_failure_outcome_on_nonzero_exit(tmp_path: Path) -> None:
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.SCRIPT,
        script_language=ScriptLanguage.PYTHON,
        script_content="import sys; sys.exit(3)",
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=True,
        is_archived=False,
    )

    outcome = await execute_script_node(
        node, repos_path=tmp_path, timeout_seconds=_GENEROUS_TIMEOUT_SECONDS
    )

    assert outcome.success is False
    assert outcome.script_exit_code == 3


async def test_execute_script_node_raises_when_missing_content(tmp_path: Path) -> None:
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.SCRIPT,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=True,
        is_archived=False,
    )

    with pytest.raises(ValueError, match="script_content"):
        await execute_script_node(
            node, repos_path=tmp_path, timeout_seconds=_GENEROUS_TIMEOUT_SECONDS
        )


async def test_execute_node_dispatches_script_type_to_docker(tmp_path: Path) -> None:
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.SCRIPT,
        script_language=ScriptLanguage.PYTHON,
        script_content="print('через execute_node')",
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=True,
        is_archived=False,
    )
    session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

    outcome = await execute_node(
        node,
        prompt=None,
        claude_session=session,
        repos_path=tmp_path,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
    )

    assert outcome.success is True
    assert "через execute_node" in (outcome.script_stdout or "")


async def test_execute_node_raises_when_llm_node_has_no_prompt(tmp_path: Path) -> None:
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.PLAIN_PROMPT,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=True,
        is_archived=False,
    )
    session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

    with pytest.raises(ValueError, match="prompt"):
        await execute_node(
            node,
            prompt=None,
            claude_session=session,
            repos_path=tmp_path,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        )


async def _make_task_with_node_log(db_session: AsyncSession) -> tuple[Task, NodeLog]:
    user = User(email=f"{uuid.uuid4()}@example.com", role=UserRole.USER)
    db_session.add(user)
    await db_session.flush()
    task = Task(
        code=f"RR-{uuid.uuid4().hex[:5]}",
        title="t",
        description="d",
        created_by=user.id,
        status=TaskStatus.IN_PROGRESS,
    )
    db_session.add(task)
    await db_session.flush()
    node_log = NodeLog(
        task_id=task.id,
        trigger_type=NodeLogTriggerType.PIPELINE,
        status=NodeLogStatus.RUNNING,
    )
    db_session.add(node_log)
    await db_session.flush()
    return task, node_log


class TestPlanAcceptedMode:
    """Раздел 9.4: после хода принятого плана сессия выходит из `plan` в выбранный режим."""

    @pytest.mark.parametrize(
        ("task_mode", "session_mode"),
        [
            (None, "acceptEdits"),
            (PermissionMode.ACCEPT_EDITS, "acceptEdits"),
            (PermissionMode.DEFAULT, "default"),
        ],
        ids=["unset", "auto", "confirm_each"],
    )
    async def test_switches_after_turn(
        self,
        db_session: AsyncSession,
        task_mode: PermissionMode | None,
        session_mode: str,
    ) -> None:
        task, node_log = await _make_task_with_node_log(db_session)

        async def _accept_plan() -> None:
            node_log.pending_plan_text = "Plan"
            node_log.status = NodeLogStatus.SUCCESS
            task.current_permission_mode = task_mode
            await db_session.commit()

        fake = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()], [make_result_message()]],
            on_query=_accept_plan,
        )

        outcome = await execute_plan_prompt_node(
            ClaudeCodeSession(client=fake),
            "составь план",
            db_session=db_session,
            node_log_id=node_log.id,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        )

        assert outcome.success is True
        assert fake.permission_modes == ["plan", session_mode]

    async def test_not_accepted_stays_in_plan(self, db_session: AsyncSession) -> None:
        _task, node_log = await _make_task_with_node_log(db_session)
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])

        await execute_plan_prompt_node(
            ClaudeCodeSession(client=fake),
            "составь план",
            db_session=db_session,
            node_log_id=node_log.id,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        )

        assert fake.permission_modes == ["plan"]


async def test_execute_plan_prompt_node_fails_when_plan_never_accepted(
    db_session: AsyncSession,
) -> None:
    _task, node_log = await _make_task_with_node_log(db_session)
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_plan_prompt_node(
        session,
        "составь план",
        db_session=db_session,
        node_log_id=node_log.id,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
    )

    assert outcome.success is False
    assert outcome.error_message is not None


async def test_execute_plan_prompt_node_propagates_llm_error(db_session: AsyncSession) -> None:
    _task, node_log = await _make_task_with_node_log(db_session)
    fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message(is_error=True)]])
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_plan_prompt_node(
        session,
        "составь план",
        db_session=db_session,
        node_log_id=node_log.id,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
    )

    assert outcome.success is False


async def test_execute_node_dispatches_plan_prompt_type(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    _task, node_log = await _make_task_with_node_log(db_session)
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.PLAN_PROMPT,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=False,
        is_archived=False,
    )

    async def _accept_plan() -> None:
        node_log.pending_plan_text = "Plan"
        node_log.status = NodeLogStatus.SUCCESS
        await db_session.commit()

    fake = FakeClaudeAgentClient(
        messages_per_query=[[make_result_message()], [make_result_message()]],
        on_query=_accept_plan,
    )
    session = ClaudeCodeSession(client=fake)

    outcome = await execute_node(
        node,
        prompt="составь план",
        claude_session=session,
        repos_path=tmp_path,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        db_session=db_session,
        node_log_id=node_log.id,
    )

    assert outcome.success is True
    assert fake.permission_modes == ["plan", "acceptEdits"]


async def test_execute_node_plan_prompt_requires_db_session_and_node_log_id(
    tmp_path: Path,
) -> None:
    node = Node(
        created_by=uuid.uuid4(),
        name="n",
        node_type=NodeType.PLAN_PROMPT,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        is_library_item=False,
        is_archived=False,
    )
    session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[]))

    with pytest.raises(ValueError, match="db_session"):
        await execute_node(
            node,
            prompt="составь план",
            claude_session=session,
            repos_path=tmp_path,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        )


class TestScriptRunnerImage:
    @pytest.mark.parametrize(
        ("node_image", "runner_image", "expected"),
        [(None, "settings:1", "settings:1"), ("own:1", None, "own:1"), (None, None, None)],
    )
    async def test_image_passed_to_runner(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        node_image: str | None,
        runner_image: str | None,
        expected: str | None,
    ) -> None:
        seen: list[str | None] = []

        async def fake_run(*, docker_image: str | None, **_: object) -> ScriptExecutionResult:
            seen.append(docker_image)
            return ScriptExecutionResult(exit_code=0, stdout="", stderr="", timed_out=False)

        monkeypatch.setattr(dispatch, "run_script_node", fake_run)
        node = Node(
            created_by=uuid.uuid4(),
            name="n",
            node_type=NodeType.SCRIPT,
            script_language=ScriptLanguage.BASH,
            script_content="echo",
            docker_image=node_image,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
            is_library_item=True,
            is_archived=False,
        )

        await execute_script_node(
            node,
            repos_path=tmp_path,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
            runner_image=runner_image,
        )

        assert seen == [expected]


class TestTimeoutExcludesUserWait:
    """Раздел 7.3: время, пока ход ждёт решения пользователя, в таймаут ноды не входит."""

    @pytest.mark.parametrize(
        ("user_wait_seconds", "success"),
        [(0.5, True), (0.0, False)],
        ids=["waits_for_user", "llm_only"],
    )
    async def test_outcome(self, user_wait_seconds: float, success: bool) -> None:
        fake = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        fake.message_delay_seconds = 0.6
        session = ClaudeCodeSession(client=fake)

        async def user_decides() -> None:
            session.user_wait_clock.begin()
            await asyncio.sleep(user_wait_seconds)
            session.user_wait_clock.end()

        waiting = asyncio.ensure_future(user_decides())
        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.4)
        await waiting

        assert outcome.success is success


class TestTimeoutCountsFromLastActivity:
    """Раздел 7.4: таймаут ноды — по неактивности, а не от начала хода."""

    @staticmethod
    def _chatty_turn(messages: int) -> list[Message]:
        chunks: list[Message] = [
            AssistantMessage(content=[TextBlock(text=f"часть {index}")], model="claude")
            for index in range(messages)
        ]
        return [*chunks, make_result_message()]

    async def test_steady_activity_not_interrupted(self) -> None:
        # Ход идёт ~1,2 с, но события приходят каждые 0,2 с — таймаут 0,5 с не срабатывает.
        fake = FakeClaudeAgentClient(messages_per_query=[self._chatty_turn(5)])
        fake.message_delay_seconds = 0.2
        session = ClaudeCodeSession(client=fake)

        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.5)

        assert outcome.success is True
        assert fake.interrupted is False

    async def test_silence_after_activity_interrupts(self) -> None:
        fake = FakeClaudeAgentClient(messages_per_query=[self._chatty_turn(3)])
        fake.message_delays = {0: 0.05, 1: 0.05, 2: 0.05, 3: 1.0}
        session = ClaudeCodeSession(client=fake)

        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.4)

        assert outcome.success is False
        assert outcome.error_message is not None
        assert outcome.error_message.startswith("Превышен таймаут выполнения")
        assert fake.interrupted is True
        assert outcome.llm_output_text is not None
        assert "часть 2" in outcome.llm_output_text

    async def test_tool_activity_resets_the_timer(self) -> None:
        tool_turn: list[Message] = []
        for index in range(4):
            tool_turn.append(
                AssistantMessage(
                    content=[ToolUseBlock(id=f"t{index}", name="Read", input={})],
                    model="claude",
                ),
            )
            tool_turn.append(
                UserMessage(
                    content=[ToolResultBlock(tool_use_id=f"t{index}", content="ok")],
                ),
            )
        fake = FakeClaudeAgentClient(messages_per_query=[[*tool_turn, make_result_message()]])
        fake.message_delay_seconds = 0.15
        session = ClaudeCodeSession(client=fake)

        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.4)

        assert outcome.success is True
        assert session.turn_progress.tool_call_count == 4

    async def test_user_wait_after_activity_is_still_excluded(self) -> None:
        fake = FakeClaudeAgentClient(messages_per_query=[self._chatty_turn(1)])
        fake.message_delays = {0: 0.05, 1: 0.7}
        session = ClaudeCodeSession(client=fake)

        async def user_decides() -> None:
            await asyncio.sleep(0.1)
            session.user_wait_clock.begin()
            await asyncio.sleep(0.5)
            session.user_wait_clock.end()

        waiting = asyncio.ensure_future(user_decides())
        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.4)
        await waiting

        assert outcome.success is True

    async def test_previous_turn_activity_ignored(self) -> None:
        fake = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()], [make_result_message()]],
        )
        session = ClaudeCodeSession(client=fake)
        await execute_llm_node_with_timeout(session, "первый", timeout_seconds=5)
        await asyncio.sleep(0.3)
        fake.message_delay_seconds = 1.0

        outcome = await execute_llm_node_with_timeout(session, "второй", timeout_seconds=0.3)

        assert outcome.success is False
        assert outcome.error_message == "Превышен таймаут выполнения (ответ модели не начался)"


class TestUserWaitPolling:
    """Раздел 7.3: пока ход ждёт решения, срок не идёт — и цикл не крутится вхолостую."""

    async def test_few_wakeups_near_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = UserWaitClock()
        wakeups: list[float | None] = []
        original_wait = asyncio.wait

        async def counting_wait(*args: Any, **kwargs: Any) -> Any:
            wakeups.append(kwargs.get("timeout"))
            return await original_wait(*args, **kwargs)

        monkeypatch.setattr("services.nodes.dispatch.asyncio.wait", counting_wait)

        async def turn() -> NodeExecutionOutcome:
            await asyncio.sleep(0.09)
            clock.begin()
            await asyncio.sleep(0.5)
            clock.end()
            return NodeExecutionOutcome(success=True)

        outcome = await dispatch._run_within_active_time(turn(), timeout_seconds=0.1, clock=clock)

        assert outcome.success
        assert len(wakeups) <= 3


class TestPartialReply:
    """Раздел 6.4: полученная до таймаута часть ответа попадает в результат ноды."""

    async def test_kept_on_timeout(self) -> None:
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text="часть ответа")], model="claude"),
                    make_result_message(),
                ],
            ],
        )
        # Часть ответа пришла сразу, затем модель замолчала дольше таймаута.
        fake.message_delays = {0: 0.01, 1: 0.8}
        session = ClaudeCodeSession(client=fake)

        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=0.4)

        assert outcome.success is False
        assert outcome.llm_output_text == "часть ответа"
        assert session.take_partial_turn_text() is None

    async def test_no_leftover_after_full_turn(self) -> None:
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text="ответ")], model="claude"),
                    make_result_message(),
                ],
            ],
        )
        session = ClaudeCodeSession(client=fake)

        outcome = await execute_llm_node_with_timeout(session, "hi", timeout_seconds=5)

        assert outcome.llm_output_text == "ответ"
        assert session.take_partial_turn_text() is None


class TestRecordSdkFailure:
    """Раздел 17.2: в `app_logs` — только ошибки взаимодействия с SDK."""

    @pytest.mark.parametrize(
        ("outcome", "logged", "message_part"),
        [
            (NodeExecutionOutcome(success=True), False, None),
            (NodeExecutionOutcome(success=False, error_message="Код возврата 1"), False, None),
            (
                NodeExecutionOutcome(
                    success=False,
                    is_transient=False,
                    error_message="authentication_failed",
                ),
                True,
                "authentication_failed",
            ),
            (
                NodeExecutionOutcome(
                    success=False,
                    session_lost=True,
                    error_message="Сбой сессии",
                    error_details="exit code 1",
                ),
                True,
                "exit code 1",
            ),
        ],
        ids=["success", "script_or_timeout", "permanent", "cli_crashed"],
    )
    async def test_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        outcome: NodeExecutionOutcome,
        logged: bool,
        message_part: str | None,
    ) -> None:
        calls: list[dict[str, object]] = []

        async def record(**kwargs: object) -> None:
            calls.append(kwargs)

        monkeypatch.setattr(dispatch, "write_app_log", record)
        task_id = uuid.uuid4()

        await record_sdk_failure(outcome, task_id=task_id, node_id=None, source="test")

        assert len(calls) == (1 if logged else 0)
        if logged:
            assert calls[0]["task_id"] == task_id
            assert message_part is not None
            assert message_part in str(calls[0]["message"])


class TestScriptTaskPaths:
    """Раздел 11.4: текст скрипта не шаблонизируется — пути задачи приходят в окружении."""

    async def test_script_saves_artifact(self, tmp_path: Path, user_files_root: Path) -> None:
        repos_path = tmp_path / "repos" / "RR-55555"
        repos_path.mkdir(parents=True)
        node = Node(
            created_by=uuid.uuid4(),
            name="n",
            node_type=NodeType.SCRIPT,
            script_language=ScriptLanguage.PYTHON,
            script_content=(
                "import os\n"
                "path = os.path.join(os.environ['TASK_ARTIFACTS_PATH'], 'report.txt')\n"
                "open(path, 'w').write(os.environ['TASK_REPOS_PATH'])\n"
            ),
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
            is_library_item=True,
            is_archived=False,
        )

        outcome = await execute_script_node(
            node,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
            repos_path=repos_path,
            # Переменная задачи с тем же именем путь не подменяет.
            env={"TASK_ARTIFACTS_PATH": "/tmp"},
        )

        assert outcome.success is True, outcome.error_message
        assert (user_files_root / "RR-55555" / "report.txt").read_text() == str(repos_path)


def _llm_node(node_type: NodeType, effort: ReasoningEffort | None) -> Node:
    return Node(
        name="n",
        node_type=node_type,
        prompt_template="go",
        reasoning_effort=effort,
        timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
    )


class TestTurnAccount:
    """Раздел 19.7: аккаунт хода выбирается по уровню и типу ноды."""

    @pytest.mark.parametrize(
        ("node_type", "effort"),
        [(NodeType.PLAIN_PROMPT, ReasoningEffort.MAX), (NodeType.SLASH_COMMAND, None)],
    )
    async def test_node_effort_and_type_routed(
        self,
        tmp_path: Path,
        node_type: NodeType,
        effort: ReasoningEffort | None,
    ) -> None:
        router = FakeTurnRouter()
        session = ClaudeCodeSession(
            client=FakeClaudeAgentClient(messages_per_query=[[make_result_message()]]),
            router=router,
        )

        outcome = await execute_node(
            _llm_node(node_type, effort),
            prompt="go",
            claude_session=session,
            repos_path=tmp_path,
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
        )

        assert router.routed == [(effort, node_type)]
        assert (outcome.success, outcome.route) == (True, FAKE_ROUTE)

    async def test_no_account_is_transient_failure(self) -> None:
        client = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        session = ClaudeCodeSession(client=client, router=FakeTurnRouter(available=False))

        outcome = await execute_llm_node(session, "go")

        assert (outcome.success, outcome.is_transient, outcome.route) == (False, True, None)
        assert outcome.error_message == "Нет доступного LLM-аккаунта"
        assert client.queries == []

    @pytest.mark.parametrize(
        ("account_transient", "expected"),
        [(True, True), (False, False), (None, False)],
        ids=["other_account", "last_account", "not_account_error"],
    )
    async def test_rejected_login_transient_with_other_account(
        self,
        account_transient: bool | None,
        expected: bool,
    ) -> None:
        messages: list[Message] = [
            make_assistant_error("authentication_failed"),
            make_result_message(is_error=True),
        ]
        session = ClaudeCodeSession(
            client=FakeClaudeAgentClient(messages_per_query=[messages]),
            router=FakeTurnRouter(transient=account_transient),
        )

        outcome = await execute_llm_node(session, "go")

        assert (outcome.success, outcome.is_transient) == (False, expected)
        assert outcome.route == FAKE_ROUTE

    @pytest.mark.parametrize("boundary", [True, False])
    async def test_boundary_routed(self, boundary: bool) -> None:
        router = FakeTurnRouter()
        session = ClaudeCodeSession(
            client=FakeClaudeAgentClient(messages_per_query=[[make_result_message()]]),
            router=router,
        )

        await execute_llm_node_with_timeout(
            session,
            "go",
            timeout_seconds=_GENEROUS_TIMEOUT_SECONDS,
            boundary=boundary,
        )

        assert router.boundaries == [(boundary, False)]

    async def test_timeout_keeps_route(self) -> None:
        client = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        client.message_delay_seconds = 1.0
        session = ClaudeCodeSession(client=client, router=FakeTurnRouter())

        outcome = await execute_llm_node_with_timeout(session, "go", timeout_seconds=0.05)

        assert (outcome.success, outcome.route) == (False, FAKE_ROUTE)
