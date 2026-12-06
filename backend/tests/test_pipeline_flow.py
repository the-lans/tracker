"""
Продолжение цепочки из 18 нод после временного сбоя на разных этапах.
"""

from pathlib import Path

import pytest
from claude_agent_sdk import Message
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.models.enums import NodeLogStatus, NodeType
from services.pipeline_orchestrator import run_pipeline
from tests.fakes import FakeClaudeAgentClient, make_result_message
from tests.test_pipeline_orchestrator import _add_node, _make_task_with_pipeline, _node_logs_for


class TestPipelineFlow:
    @pytest.mark.parametrize("failure_at", [0, 8, 17])
    @pytest.mark.parametrize("automatic_retry", [False, True])
    async def test_continue(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        failure_at: int,
        automatic_retry: bool,
    ) -> None:
        task = await _make_task_with_pipeline(db_session)
        nodes = [
            await _add_node(
                db_session,
                task,
                order_index=index,
                node_type=NodeType.PLAIN_PROMPT,
                prompt_template=f"Шаг {index + 1}",
                max_retries=2 if automatic_retry else 1,
                retry_base_delay_seconds=0,
            )
            for index in range(18)
        ]
        messages: list[list[Message]] = [[make_result_message()] for _ in range(failure_at)]
        messages.append([make_result_message(is_error=True)])
        if automatic_retry:
            messages.extend([[make_result_message()] for _ in range(18 - failure_at)])
        session = ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=messages))
        outcome = await run_pipeline(
            db_session, task=task, claude_session=session, repos_path=tmp_path
        )
        if not automatic_retry:
            assert not outcome.completed
            assert outcome.failed_order_index == failure_at
            session = ClaudeCodeSession(
                client=FakeClaudeAgentClient(
                    messages_per_query=[[make_result_message()] for _ in range(18 - failure_at)]
                )
            )
            outcome = await run_pipeline(
                db_session,
                task=task,
                claude_session=session,
                repos_path=tmp_path,
                start_after_order_index=failure_at - 1,
            )
        assert outcome.completed
        logs = await _node_logs_for(db_session, task.id)
        assert len(logs) == 19
        for node in nodes:
            attempts = [log for log in logs if log.node_id == node.id]
            assert len(attempts) == (2 if node.id == nodes[failure_at].id else 1)
            assert sum(log.status is NodeLogStatus.SUCCESS for log in attempts) == 1
        assert sum(log.status is NodeLogStatus.FAILED for log in logs) == 1
