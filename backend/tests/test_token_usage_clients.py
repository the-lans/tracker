"""
Расход передаётся адаптерами SDK, включая ошибочные ходы.
"""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_client import ClientCallbacks
from clients.agent_session import AgentSession
from clients.agent_types import AgentEvent
from clients.codex_agent import CodexRuntimeConfig
from clients.codex_client import CodexClient
from db.models.users import User
from services.plan_mode import ActiveNodeContext
from services.token_usage import UsageRecorder
from tests.fakes import FakeClaudeAgentClient, make_result_message
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_token_measurement import route, usage
from tests.test_token_usage import setup_log


class TestUsageClients:
    @pytest.mark.parametrize("error", [False, True])
    async def test_claude_usage(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
        error: bool,
    ) -> None:
        _, log = await setup_log(db_session, current_user)
        monkeypatch.setattr(
            "services.token_usage.async_session_factory", _non_closing_session_factory(db_session)
        )
        message = replace(
            make_result_message(is_error=error), usage={"input_tokens": 1000, "output_tokens": 100}
        )
        fake = FakeClaudeAgentClient(messages_per_query=[[message]])
        recorder = UsageRecorder(ActiveNodeContext(node_log_id=log.id, task_id=log.task_id))
        session = AgentSession(client=fake, on_usage=recorder)
        await session.connect()
        try:
            result = await session.send_and_collect_text(
                "Проверить", route=route("claude-sonnet-4-5")
            )
            assert result.is_error is error
        finally:
            await session.disconnect()
        await db_session.refresh(log)
        assert log.token_usage and log.token_usage["input_tokens"] == 1000
        assert log.token_usage["turns"] == 1

    async def test_codex_usage(self, *, tmp_path: Path) -> None:
        callback = AsyncMock()
        client = CodexClient(
            CodexRuntimeConfig(
                cwd=str(tmp_path),
                config_dir=tmp_path,
                cli_path=None,
                env={},
                authorize=AsyncMock(),
                max_turns=None,
            ),
            ClientCallbacks(usage=callback),
        )

        async def events(*_args: object, **_kwargs: object) -> AsyncIterator[AgentEvent]:
            for count in (100, 300, 300):
                yield AgentEvent(
                    kind="thread/tokenUsage/updated",
                    turn_id="turn",
                    event_id=str(count),
                    payload={"tokenUsage": {"total": usage(count, count // 10)}},
                )
            yield AgentEvent(
                kind="turn/completed",
                turn_id="turn",
                event_id="done",
                payload={"turn": {"id": "turn", "status": "completed"}},
            )

        client.runtime = SimpleNamespace(  # type: ignore[assignment]
            config=client.runtime.config,
            native_id="thread",
            connect=AsyncMock(),
            events=events,
        )
        result = await client.run("hello", route=route("gpt-5.3-codex", "openai"))
        callback.assert_awaited_once()
        assert result.result.usage and result.result.usage["input_tokens"] == 300
        assert callback.call_args.args[0].usage == result.result.usage
