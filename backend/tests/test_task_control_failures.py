"""Гонки результата агента и отказов Redis."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from inspect import getcoroutinestate
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from claude_agent_sdk import AssistantMessage, CLIConnectionError, Message, TextBlock
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.models.enums import NodeLogStatus, NodeLogTriggerType, NodeType, TaskStatus
from db.models.logs import NodeLog
from services.manual_queue import enqueue_freeform_prompt_run, process_manual_queue_once
from services.node_runs import apply_node_outcome, start_node_log
from services.nodes.dispatch import NodeExecutionOutcome
from services.pipeline_orchestrator import StopGuard, run_pipeline
from services.task_control import TaskControlUnavailableError, run_stoppable
from services.task_status import fail_task_after_error
from tests.fakes import FakeClaudeAgentClient
from tests.test_manual_queue import _enqueue_library_run
from tests.test_manual_queue import _make_task as _make_manual_task
from tests.test_pipeline_orchestrator import _add_node, _make_task_with_pipeline
from tests.test_task_status import _make_task


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("services.task_control._CONTROL_RETRY_DELAYS", (0, 0))


class TestTaskControlFailures:
    async def test_saves_ready_result(self, db_session: AsyncSession) -> None:
        task = await _make_task(db_session)
        log = await start_node_log(
            db_session,
            NodeLog(
                task_id=task.id,
                trigger_type=NodeLogTriggerType.FREEFORM_MANUAL,
            ),
        )
        ready = asyncio.Event()
        calls = 0

        async def check() -> bool:
            nonlocal calls
            calls += 1
            if calls > 1:
                if calls == 4:
                    ready.set()
                raise RedisConnectionError("DNS")
            return False

        async def execute() -> NodeExecutionOutcome:
            await ready.wait()
            return NodeExecutionOutcome(
                success=True, llm_output_text="Ответ без повторного запуска"
            )

        abort = AsyncMock()
        outcome = await run_stoppable(
            execute(),
            redis_client=AsyncMock(),
            task_id=task.id,
            is_stop_requested=check,
            on_stop=abort,
        )
        assert outcome is not None
        apply_node_outcome(log, outcome)
        await db_session.commit()
        await db_session.refresh(log)
        assert log.status is NodeLogStatus.SUCCESS
        assert log.llm_output_text == "Ответ без повторного запуска"
        abort.assert_not_awaited()

    @pytest.mark.parametrize("recovered", [True, False])
    async def test_retry_outcome(self, recovered: bool) -> None:
        check = AsyncMock(
            side_effect=(
                [False, RedisConnectionError("DNS"), True]
                if recovered
                else [False] + [RedisConnectionError("DNS")] * 3
            )
        )
        abort = AsyncMock()
        cancelled = asyncio.Event()

        async def execute() -> str:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return "Ответ"

        execution = run_stoppable(
            execute(),
            redis_client=AsyncMock(),
            task_id=uuid.uuid4(),
            is_stop_requested=check,
            on_stop=abort,
        )
        if recovered:
            assert await execution is None
        else:
            with pytest.raises(TaskControlUnavailableError, match="Инфраструктурный сбой Tracker"):
                await execution
            assert check.await_count == 4
        assert cancelled.is_set()
        abort.assert_awaited_once()

    @pytest.mark.parametrize("error", [TaskControlUnavailableError(), RedisConnectionError("DNS")])
    async def test_infrastructure_message(
        self,
        db_session: AsyncSession,
        error: Exception,
    ) -> None:
        task = await _make_task(db_session, status=TaskStatus.IN_PROGRESS)
        log = await start_node_log(
            db_session,
            NodeLog(
                task_id=task.id,
                trigger_type=NodeLogTriggerType.FREEFORM_MANUAL,
            ),
        )
        await fail_task_after_error(db_session, task_id=task.id, error=error)
        await db_session.refresh(log)
        await db_session.refresh(task)
        assert task.status is TaskStatus.FAILED
        assert log.status is NodeLogStatus.FAILED
        assert log.error_message is not None
        assert "Инфраструктурный сбой Tracker" in log.error_message
        assert "Claude Code" not in log.error_message

    async def test_initial_failure(self) -> None:
        execute = AsyncMock(return_value="Ответ")
        coroutine = execute()
        check = AsyncMock(side_effect=RedisConnectionError("DNS"))
        with pytest.raises(TaskControlUnavailableError):
            await run_stoppable(
                coroutine,
                redis_client=AsyncMock(),
                task_id=uuid.uuid4(),
                is_stop_requested=check,
                on_stop=AsyncMock(),
            )
        assert getcoroutinestate(coroutine) == "CORO_CLOSED"
        execute.assert_not_awaited()
        assert check.await_count == 3

    async def test_signal_failure_rechecks_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        signal = AsyncMock(side_effect=[RedisConnectionError("DNS"), True])
        monkeypatch.setattr("services.task_control.wait_for_task_signal", signal)
        check = AsyncMock(side_effect=[False, False, True])
        abort = AsyncMock()
        result = await run_stoppable(
            asyncio.sleep(3600, result="Ответ"),
            redis_client=AsyncMock(),
            task_id=uuid.uuid4(),
            is_stop_requested=check,
            on_stop=abort,
        )
        assert result is None
        assert signal.await_count == 1
        abort.assert_awaited_once()

    async def test_check_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("services.task_control._CONTROL_IO_TIMEOUT_SECONDS", 0.001)
        calls = 0

        async def hang() -> bool:
            nonlocal calls
            calls += 1
            await asyncio.Event().wait()
            return False

        with pytest.raises(TaskControlUnavailableError):
            await run_stoppable(
                asyncio.sleep(3600, result="Ответ"),
                redis_client=AsyncMock(),
                task_id=uuid.uuid4(),
                is_stop_requested=hang,
                on_stop=AsyncMock(),
            )
        assert calls == 3

    @pytest.mark.parametrize("kind", ["freeform", "library", "pipeline"])
    @pytest.mark.parametrize("abort_fails", [False, True])
    async def test_saves_partial_reply(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
        abort_fails: bool,
    ) -> None:
        if kind == "pipeline":
            task = await _make_task_with_pipeline(db_session)
            await _add_node(
                db_session,
                task,
                order_index=0,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template="Запрос",
            )
        elif kind == "library":
            task, _, _ = await _enqueue_library_run(db_session)
        else:
            task, user_id = await _make_manual_task(db_session)
            await enqueue_freeform_prompt_run(
                db_session,
                task_id=task.id,
                raw_prompt_text="Запрос",
                requested_by=user_id,
            )
        task_id = task.id
        ready = asyncio.Event()
        fake = FakeClaudeAgentClient(messages_per_query=[])

        async def stream() -> AsyncIterator[Message]:
            yield AssistantMessage(
                content=[TextBlock(text="Уже выполненные действия")], model="claude"
            )
            ready.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(fake, "receive_response", stream)
        if abort_fails:
            monkeypatch.setattr(
                fake, "interrupt", AsyncMock(side_effect=CLIConnectionError("Прерывание"))
            )
        else:
            # После interrupt вычитка хвоста завершается сразу.
            async def interrupt() -> None:
                async def drained() -> AsyncIterator[Message]:
                    if False:
                        yield

                monkeypatch.setattr(fake, "receive_response", drained)

            monkeypatch.setattr(fake, "interrupt", interrupt)
        session = ClaudeCodeSession(client=fake)

        async def check(*args: object) -> None:
            if not ready.is_set():
                return None
            raise RedisConnectionError("DNS")

        async def wait_signal(*args: object, **kwargs: object) -> bool:
            await ready.wait()
            return True

        monkeypatch.setattr("services.task_control.wait_for_task_signal", wait_signal)
        monkeypatch.setattr("services.pipeline_orchestrator.read_task_control", check)
        recover = AsyncMock()
        with pytest.raises(TaskControlUnavailableError) as caught:
            if kind == "pipeline":
                await run_pipeline(
                    db_session,
                    task=task,
                    claude_session=session,
                    repos_path=tmp_path,
                    stop_guard=StopGuard(redis_client=redis_client, task_id=task_id),
                    recover_session=recover,
                )
            else:
                await process_manual_queue_once(
                    db_session,
                    task=task,
                    claude_session=session,
                    repos_path=tmp_path,
                    redis_client=redis_client,
                )
        await fail_task_after_error(db_session, task_id=task_id, error=caught.value)
        logs = list(
            (await db_session.scalars(sa.select(NodeLog).where(NodeLog.task_id == task_id))).all()
        )
        assert len(logs) == 1
        assert logs[0].status is NodeLogStatus.FAILED
        assert logs[0].llm_output_text == "Уже выполненные действия"
        assert "Инфраструктурный сбой Tracker" in (logs[0].error_message or "")
        await db_session.refresh(task)
        assert task.status is TaskStatus.FAILED
        assert len(fake.queries) == 1
        recover.assert_not_awaited()


class TestControlRecovery:
    async def test_signal_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        check = AsyncMock(side_effect=[False, False, False, True])
        signal = AsyncMock(side_effect=RedisConnectionError("DNS"))
        monkeypatch.setattr("services.task_control.wait_for_task_signal", signal)
        monkeypatch.setattr("services.task_control._STOP_POLL_SECONDS", 0)
        abort = AsyncMock()
        executions = 0

        async def execute() -> None:
            nonlocal executions
            executions += 1
            await asyncio.Event().wait()

        await run_stoppable(
            execute(),
            redis_client=AsyncMock(),
            task_id=uuid.uuid4(),
            is_stop_requested=check,
            on_stop=abort,
        )
        assert executions == 1
        assert signal.await_count == 2
        abort.assert_awaited_once()

    async def test_dns_recovery_without_restart(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("services.task_control._CONTROL_RETRY_DELAYS", (0,) * 6)
        check = AsyncMock(side_effect=[False, *([RedisConnectionError("DNS")] * 5), True])
        abort = AsyncMock()
        executions = 0

        async def execute() -> None:
            nonlocal executions
            executions += 1
            await asyncio.Event().wait()

        await run_stoppable(
            execute(),
            redis_client=AsyncMock(),
            task_id=uuid.uuid4(),
            is_stop_requested=check,
            on_stop=abort,
        )
        assert executions == 1
        assert check.await_count == 7
        abort.assert_awaited_once()
