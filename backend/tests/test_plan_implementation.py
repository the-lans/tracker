"""
Принятый план реализуется до следующей ноды и переживает прерывания.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import pytest
import sqlalchemy as sa
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.models.enums import NodeLogStatus, NodeLogTriggerType, NodeType, PermissionMode, TaskStatus
from db.models.logs import NodeLog
from db.models.pipelines import Node, TaskNode
from services.agent_prompts import load_prompt_texts
from services.limit_wait import _waiting_node_type
from services.llm_account_choice import LlmLimitWaitError
from services.node_history import accepted_plan_text
from services.nodes import dispatch
from services.nodes.dispatch import NodeExecutionOutcome
from services.pipeline_orchestrator import StopGuard, run_pipeline
from services.plan_execution import (
    PLAN_COMPLETE,
    PLAN_IMPLEMENTING,
    PlanImplementationResult,
    implementation_prompt,
)
from services.plan_mode import (
    CUSTOM_ANSWER_OPTION,
    ActiveNodeContext,
    PlanDecisionOption,
    build_can_use_tool_callback,
    encode_decision,
)
from services.task_control import TaskControlCommand, clear_task_control, request_task_control
from services.task_status import first_unfinished_order_index
from tests.fakes import FakeClaudeAgentClient, make_result_message, patch_plan_mode_signals
from tests.test_pipeline_orchestrator import _add_node, _make_task_with_pipeline, _node_logs_for
from tests.test_plan_mode import _TEST_TOOL_CONTEXT, _non_closing_session_factory, _question

if TYPE_CHECKING:
    from claude_agent_sdk import Message
    from claude_agent_sdk.types import CanUseTool
    from httpx import AsyncClient
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.tasks import Task


async def setup_plan(
    db: AsyncSession,
    redis: Redis,
) -> tuple[Task, ActiveNodeContext, CanUseTool]:
    task = await _make_task_with_pipeline(db)
    await _add_node(
        db,
        task,
        order_index=0,
        node_type=NodeType.PLAN_PROMPT,
        prompt_template="Plan then implement",
        max_retries=0,
    )
    await _add_node(
        db,
        task,
        order_index=1,
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="Review. Do not modify files.",
    )
    context = ActiveNodeContext()
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db),
        redis_client=redis,
        decision_wait_timeout_seconds=5,
    )
    return task, context, callback


class TestPlanImplementation:
    @pytest.mark.parametrize(
        ("auto_accept", "error", "text", "completed"),
        [
            (True, False, "1. Add validation", True),
            (False, False, "1. Add validation", False),
            (True, True, "1. Add validation", False),
            (True, False, "   ", False),
        ],
    )
    async def test_plan_result_without_exit_tool(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        auto_accept: bool,
        error: bool,
        text: str,
        completed: bool,
    ) -> None:
        task, context, _callback = await setup_plan(db_session, redis_client)
        task.auto_accept_plan = auto_accept
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [replace(make_result_message(is_error=error), result=text)],
                [make_result_message()],
                [make_result_message()],
            ]
        )

        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            active_node_context=context,
        )

        assert outcome.completed is completed
        assert len(fake.queries) == (3 if completed else 1)
        logs = await _node_logs_for(db_session, task.id)
        if completed:
            assert logs[0].pending_plan_text == text
            assert logs[0].user_input_text == PlanDecisionOption.ACCEPT_AUTO
            assert logs[0].plan_execution is not None
            assert logs[0].plan_execution["phase"] == PLAN_COMPLETE
            assert fake.permission_modes == ["plan", "acceptEdits"]
        else:
            assert logs[0].status is NodeLogStatus.FAILED

    @pytest.mark.parametrize(
        "option", [None, PlanDecisionOption.ACCEPT_AUTO, PlanDecisionOption.ACCEPT_DEFAULT]
    )
    @pytest.mark.parametrize("extra_node", [False, True])
    async def test_implements_before_review(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        option: PlanDecisionOption | None,
        extra_node: bool,
    ) -> None:
        task, context, callback = await setup_plan(db_session, redis_client)
        if extra_node:
            await _add_node(
                db_session,
                task,
                order_index=2,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template="Collect diagnostics. Do not modify files.",
            )
        task.auto_accept_plan = option is None
        marker = tmp_path / "implemented.txt"
        decisions = []

        async def answer(**_kwargs: object) -> bool:
            log = await db_session.get(NodeLog, context.node_log_id)
            assert log is not None
            if log.pending_plan_text is not None:
                decisions.append(log.pending_plan_text)
                log.user_input_text = option
            else:
                assert log.pending_options
                log.user_input_text = str(log.pending_options[0]["id"])
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, answer)

        async def turn() -> None:
            if context.plan_mode:
                result = await callback(
                    "ExitPlanMode", {"plan": "Add validation"}, _TEST_TOOL_CONTEXT
                )
                assert isinstance(result, PermissionResultDeny) and result.interrupt
            elif len(fake.queries) == 2:
                log = await db_session.get(NodeLog, context.node_log_id)
                assert log is not None and log.status is NodeLogStatus.RUNNING
                assert log.finished_at is None
                assert log.plan_execution is not None
                assert log.plan_execution["phase"] == PLAN_IMPLEMENTING
                assert await first_unfinished_order_index(db_session, task.id) == 0
                assert await accepted_plan_text(db_session, task.id) == "Add validation"
                await db_session.refresh(task, ["session_id"])
                assert task.session_id == "sess-1"
                assert not context.plan_accepted
                assert isinstance(
                    await callback("Write", {}, _TEST_TOOL_CONTEXT),
                    PermissionResultAllow,
                )
                question = {"questions": [_question("Какую проверку?", "Unit", "Integration")]}
                assert isinstance(
                    await callback("AskUserQuestion", question, _TEST_TOOL_CONTEXT),
                    PermissionResultAllow,
                )
                assert await accepted_plan_text(db_session, task.id) == "Add validation"
                marker.write_text("done")
            else:
                assert marker.read_text() == "done"

        messages: list[list[Message]] = [
            [make_result_message(is_error=True, terminal_reason="aborted_tools")],
            [make_result_message()],
            [make_result_message()],
        ]
        if extra_node:
            messages.append([make_result_message()])
        fake = FakeClaudeAgentClient(
            messages_per_query=messages,
            on_query=turn,
        )
        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            active_node_context=context,
        )
        assert outcome.completed
        assert fake.queries == [
            "Plan then implement",
            implementation_prompt("Add validation"),
            "Review. Do not modify files.",
            *(["Collect diagnostics. Do not modify files."] if extra_node else []),
        ]
        assert decisions == ([] if option is None else ["Add validation"])
        assert fake.permission_modes == [
            "plan",
            "default" if option == PlanDecisionOption.ACCEPT_DEFAULT else "acceptEdits",
        ]
        logs = await _node_logs_for(db_session, task.id)
        assert len(logs) == (3 if extra_node else 2)
        assert all(log.status is NodeLogStatus.SUCCESS for log in logs)
        assert logs[0].status is NodeLogStatus.SUCCESS
        assert logs[0].plan_execution is not None
        assert logs[0].plan_execution["phase"] == PLAN_COMPLETE

    @pytest.mark.parametrize("stop", [False, True])
    async def test_resumes_implementation_without_replanning(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        stop: bool,
    ) -> None:
        task, context, callback = await setup_plan(db_session, redis_client)
        task.auto_accept_plan = True
        gate_types: list[NodeType | None] = []

        async def gate(*, node_type: NodeType | None = None) -> None:
            gate_types.append(node_type)

        async def first_turn() -> None:
            if context.plan_mode:
                await callback("ExitPlanMode", {"plan": "Keep partial work"}, _TEST_TOOL_CONTEXT)
            else:
                (tmp_path / "partial.txt").write_text("preserve")
                if stop:
                    await request_task_control(redis_client, task.id, TaskControlCommand.STOP)
                    await asyncio.Future()

        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [make_result_message(is_error=True, terminal_reason="aborted_tools")],
                [make_result_message(is_error=True)],
            ],
            on_query=first_turn,
        )
        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            active_node_context=context,
            limit_gate=gate,
            stop_guard=StopGuard(redis_client=redis_client, task_id=task.id),
        )
        assert not outcome.completed
        assert outcome.failed_order_index == 0
        assert outcome.stopped is stop
        assert await first_unfinished_order_index(db_session, task.id) == 0
        assert await accepted_plan_text(db_session, task.id) == "Keep partial work"
        await clear_task_control(redis_client, task.id)
        log = (await _node_logs_for(db_session, task.id))[0]
        assert log.status is (NodeLogStatus.STOPPED if stop else NodeLogStatus.FAILED)

        async def resume_turn() -> None:
            assert not context.plan_mode
            assert (tmp_path / "partial.txt").read_text() == "preserve"

        resumed = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()], [make_result_message()]],
            on_query=resume_turn,
        )
        result = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=resumed),
            repos_path=tmp_path,
            active_node_context=context,
            limit_gate=gate,
        )
        assert result.completed
        assert resumed.queries == [
            implementation_prompt("Keep partial work"),
            "Review. Do not modify files.",
        ]

        assert gate_types == [NodeType.PLAN_PROMPT, NodeType.PLAIN_PROMPT, NodeType.PLAIN_PROMPT]

    @pytest.mark.parametrize("stale", [False, True])
    @pytest.mark.parametrize("notice", [None, "Пользователь ответил: использовать PostgreSQL"])
    async def test_recovers_accepted_plan_after_worker_loss(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        stale: bool,
        notice: str | None,
    ) -> None:
        task, context, _callback = await setup_plan(db_session, redis_client)
        node_id = await db_session.scalar(
            sa.select(Node.id).where(Node.pipeline_id == task.pipeline_id, Node.order_index == 0)
        )
        state = {
            "phase": PLAN_IMPLEMENTING,
            "plan": "Saved plan",
            "permission_mode": "default",
        }
        log = NodeLog(
            task_id=task.id,
            node_id=node_id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.RUNNING,
            decision_checkpoint={"recovery_notice": notice} if notice else None,
            plan_execution={"phase": "planning"} if stale else state,
        )
        db_session.add(log)
        await db_session.flush()
        if stale:
            # Callback обновил БД в отдельной сессии, текущая ORM-карта устарела.
            await db_session.execute(
                sa.update(NodeLog)
                .where(NodeLog.id == log.id)
                .values(plan_execution=state)
                .execution_options(synchronize_session=False),
            )
        task.current_permission_mode = PermissionMode.DEFAULT
        await db_session.commit()
        fake = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()], [make_result_message()]]
        )
        result = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            active_node_context=context,
        )
        assert result.completed
        assert fake.queries == [
            implementation_prompt("Saved plan", recovery_notice=notice),
            "Review. Do not modify files.",
        ]
        assert fake.permission_modes == ["default"]

    async def test_waits_for_limit_without_losing_plan(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, context, callback = await setup_plan(db_session, redis_client)
        task.auto_accept_plan = True
        until = datetime.now(UTC) + timedelta(minutes=10)
        original = dispatch.execute_llm_node_with_timeout
        calls = 0

        async def execute(
            session: ClaudeCodeSession,
            prompt: str,
            **kwargs: Any,
        ) -> NodeExecutionOutcome:
            nonlocal calls
            calls += 1
            if calls == 2:
                return NodeExecutionOutcome(success=False, limit_wait_until=until)
            return await original(session, prompt, **kwargs)

        monkeypatch.setattr(dispatch, "execute_llm_node_with_timeout", execute)

        async def accept() -> None:
            await callback("ExitPlanMode", {"plan": "Keep accepted plan"}, _TEST_TOOL_CONTEXT)

        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [make_result_message(is_error=True, terminal_reason="aborted_tools")]
            ],
            on_query=accept,
        )
        with pytest.raises(LlmLimitWaitError) as exc:
            await run_pipeline(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                active_node_context=context,
            )
        assert exc.value.until == until
        assert fake.queries == ["Plan then implement"]
        assert await first_unfinished_order_index(db_session, task.id) == 0
        assert await accepted_plan_text(db_session, task.id) == "Keep accepted plan"
        task.limit_wait_order_index = 0
        await db_session.flush()
        assert await _waiting_node_type(db_session, task) is NodeType.PLAIN_PROMPT
        monkeypatch.setattr(dispatch, "execute_llm_node_with_timeout", original)
        resumed = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()], [make_result_message()]]
        )
        result = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=resumed),
            repos_path=tmp_path,
            active_node_context=context,
        )
        assert result.completed
        assert resumed.queries[0] == implementation_prompt("Keep accepted plan")


class TestPlanResultContract:
    @pytest.mark.parametrize(
        "status", ["blocked", "needs_input", "missing", "invalid", "whitespace", "wrong_protocol"]
    )
    async def test_incomplete_result_blocks_next_node(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        status: str,
    ) -> None:
        task, context, callback = await setup_plan(db_session, redis_client)
        await db_session.execute(
            sa.update(TaskNode).where(TaskNode.task_id == task.id).values(pause_after=True)
        )
        task.auto_accept_plan = True

        async def unexpected_pause() -> NoReturn:
            raise AssertionError("Незавершённая реализация не должна вызывать паузу после ноды")

        payload = {
            "protocol": "tracker-plan-result-v1",
            "status": status,
            "summary": "Нужен доступ. Реализация не выполнена.",
        }
        if status == "whitespace":
            payload.update(status="completed", summary="   ")
        if status == "wrong_protocol":
            payload.update(status="completed", protocol="old-protocol")
        raw = "Не могу выполнить план: нужен доступ" if status == "missing" else json.dumps(payload)

        async def accept() -> None:
            await callback("ExitPlanMode", {"plan": "Implement feature"}, _TEST_TOOL_CONTEXT)

        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [make_result_message(is_error=True, terminal_reason="aborted_tools")],
                [replace(make_result_message(), result=raw)],
            ],
            on_query=accept,
        )
        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=ClaudeCodeSession(client=fake),
            repos_path=tmp_path,
            active_node_context=context,
            pause_after_node=unexpected_pause,
        )
        assert not outcome.completed
        assert outcome.failed_order_index == 0
        assert len(fake.queries) == 2
        logs = await _node_logs_for(db_session, task.id)
        assert len(logs) == 1
        assert logs[0].status is NodeLogStatus.FAILED
        assert logs[0].plan_execution is not None
        assert logs[0].plan_execution["phase"] == PLAN_IMPLEMENTING
        if status in ("blocked", "needs_input"):
            assert logs[0].error_message == payload["summary"]
            assert logs[0].plan_execution["result"]["status"] == status

    async def test_worker_loss_preserves_session_id(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
    ) -> None:
        class WorkerLost(BaseException):
            pass

        task, context, callback = await setup_plan(db_session, redis_client)
        task.auto_accept_plan = True

        async def turn() -> None:
            if context.plan_mode:
                await callback("ExitPlanMode", {"plan": "Implement feature"}, _TEST_TOOL_CONTEXT)
            else:
                raise WorkerLost

        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [make_result_message(is_error=True, terminal_reason="aborted_tools")],
                [make_result_message()],
            ],
            on_query=turn,
        )
        with pytest.raises(WorkerLost):
            await run_pipeline(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                active_node_context=context,
            )
        await db_session.refresh(task)
        assert task.session_id == "sess-1"
        log = (await _node_logs_for(db_session, task.id))[0]
        assert log.status is NodeLogStatus.RUNNING
        assert log.plan_execution is not None
        assert log.plan_execution["phase"] == PLAN_IMPLEMENTING

    async def test_reported_blocker_is_not_sdk_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unexpected_log(**_kwargs: Any) -> None:
            raise AssertionError("A reported blocker is not an SDK failure")

        monkeypatch.setattr(dispatch, "write_app_log", unexpected_log)
        result = PlanImplementationResult(
            protocol="tracker-plan-result-v1",
            status="blocked",
            summary="Нужен доступ",
        )
        await dispatch.record_sdk_failure(
            NodeExecutionOutcome(success=False, is_transient=False, plan_result=result),
            task_id=uuid.uuid4(),
            node_id=None,
            source="test",
        )


class TestRecoveryPrompt:
    @pytest.mark.parametrize("source", ["decision_checkpoint", "plan_execution"])
    @pytest.mark.parametrize(
        ("key", "values"),
        [
            ("message.recovered_answers", {"answers": "saved answer"}),
            (
                "message.revise_recovered_plan",
                {"plan": "original draft", "feedback": "saved feedback"},
            ),
        ],
    )
    async def test_repeated_recovery(
        self,
        *,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        source: str,
        key: str,
        values: dict[str, str],
    ) -> None:
        task, context, _callback = await setup_plan(db_session, redis_client)
        node_id = await db_session.scalar(
            sa.select(Node.id).where(Node.pipeline_id == task.pipeline_id, Node.order_index == 0)
        )
        recovery = {
            "recovery_notice": "old materialized instruction",
            "recovery_prompt": {"key": key, "values": values},
        }
        state: dict[str, Any] = {
            "phase": PLAN_IMPLEMENTING,
            "plan": "Saved plan",
            "permission_mode": "default",
        }
        if source == "plan_execution":
            state.update(recovery)
        db_session.add(
            NodeLog(
                task_id=task.id,
                node_id=node_id,
                trigger_type=NodeLogTriggerType.PIPELINE,
                status=NodeLogStatus.RUNNING,
                decision_checkpoint=recovery if source == "decision_checkpoint" else None,
                plan_execution=state,
            )
        )
        task.current_permission_mode = PermissionMode.DEFAULT
        await db_session.commit()
        revision = 0
        for index in range(3):
            template = f"instruction-{index}: " + " / ".join(f"{{{name}}}" for name in values)
            saved = await admin_client.put(
                f"/agent-prompts/{key}", json={"text": template, "revision": revision}
            )
            assert saved.status_code == 200
            revision = saved.json()["revision"]
            finished = index == 2
            result = replace(
                make_result_message(),
                result=json.dumps(
                    {
                        "protocol": "tracker-plan-result-v1",
                        "status": "completed" if finished else "blocked",
                        "summary": "done" if finished else "temporary blocker",
                    }
                ),
            )
            fake = FakeClaudeAgentClient(messages_per_query=[[result], [make_result_message()]])
            fake.prompt_texts = await load_prompt_texts(db_session)
            outcome = await run_pipeline(
                db_session,
                task=task,
                claude_session=ClaudeCodeSession(client=fake),
                repos_path=tmp_path,
                active_node_context=context,
            )
            assert outcome.completed is finished
            assert template.format(**values) in fake.queries[0]
            assert "old materialized instruction" not in fake.queries[0]
            if index:
                assert f"instruction-{index - 1}:" not in fake.queries[0]


class TestInteractivePlanning:
    @pytest.mark.parametrize("rounds", [1, 2])
    async def test_questions_then_plan(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        rounds: int,
    ) -> None:
        task, context, callback = await setup_plan(db_session, redis_client)
        request_input = context.request_planning_input
        assert request_input is not None

        async def without_transaction(text: str) -> str | None:
            assert not db_session.in_transaction()
            return await request_input(text)

        context.request_planning_input = without_transaction
        seen: list[str] = []

        async def answer(**_kwargs: object) -> bool:
            log = await db_session.get(NodeLog, context.node_log_id)
            assert log is not None and log.attempt_number == 1
            await db_session.refresh(task)
            if log.pending_plan_text:
                assert task.status is TaskStatus.PLAN_REVIEW
                log.user_input_text = PlanDecisionOption.ACCEPT_AUTO
            else:
                assert task.status is TaskStatus.AWAITING_INPUT
                assert log.status is NodeLogStatus.AWAITING_DECISION
                assert log.plan_execution == {"phase": "planning"}
                assert log.pending_question is not None
                seen.append(log.pending_question)
                log.user_input_text = encode_decision(
                    CUSTOM_ANSWER_OPTION, feedback_text=f"Ответ {len(seen)}\nВторая строка ответа"
                )
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, answer)

        async def turn() -> None:
            if len(fake.queries) == rounds + 1:
                result = await callback(
                    "ExitPlanMode", {"plan": "Согласованный план"}, _TEST_TOOL_CONTEXT
                )
                assert isinstance(result, PermissionResultDeny) and result.interrupt

        messages: list[list[Message]] = [
            [replace(make_result_message(), result=f"Уточнение {number + 1}?")]
            for number in range(rounds)
        ]
        messages.extend(
            [
                [make_result_message(is_error=True, terminal_reason="aborted_tools")],
                [make_result_message()],
                [make_result_message()],
            ]
        )
        fake = FakeClaudeAgentClient(messages_per_query=messages, on_query=turn)
        session = ClaudeCodeSession(client=fake)
        context.user_wait_clock = session.user_wait_clock
        outcome = await run_pipeline(
            db_session,
            task=task,
            claude_session=session,
            repos_path=tmp_path,
            active_node_context=context,
        )
        assert outcome.completed
        assert seen == [f"Уточнение {number + 1}?" for number in range(rounds)]
        assert len(fake.queries) == rounds + 3
        assert all(f"Ответ {number + 1}" in fake.queries[number + 1] for number in range(rounds))
        assert all("\nВторая строка ответа" in fake.queries[number + 1] for number in range(rounds))
        assert fake.queries[-2] == implementation_prompt("Согласованный план")
        logs = await _node_logs_for(db_session, task.id)
        assert len(logs) == 2 and all(log.attempt_number == 1 for log in logs)
        assert all(log.status is NodeLogStatus.SUCCESS for log in logs)
        assert not session.user_wait_clock.is_waiting()

    async def test_cancel_pending_question(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, context, _callback = await setup_plan(db_session, redis_client)
        started = asyncio.Event()

        async def wait(**_kwargs: object) -> bool:
            started.set()
            await asyncio.Event().wait()
            return False

        patch_plan_mode_signals(monkeypatch, wait)
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [replace(make_result_message(), result="Какие условия нужны?")],
            ]
        )
        session = ClaudeCodeSession(client=fake)
        context.user_wait_clock = session.user_wait_clock
        operation = asyncio.create_task(
            run_pipeline(
                db_session,
                task=task,
                claude_session=session,
                repos_path=tmp_path,
                active_node_context=context,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert not operation.done() and session.user_wait_clock.is_waiting()
            await context.cancel_decision_wait()
            with pytest.raises(asyncio.CancelledError):
                await operation
            await db_session.refresh(task)
            assert task.status is TaskStatus.IN_PROGRESS
            assert not session.user_wait_clock.is_waiting()
            assert len(fake.queries) == 1
        finally:
            if not operation.done():
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
