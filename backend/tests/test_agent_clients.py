"""
Контракт двух клиентов, передача контекста и обязательная политика.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from clients.agent_client import AgentClient
from clients.agent_permissions import PolicyServer, ToolDecision
from clients.agent_session import AgentSession
from clients.agent_types import SessionRef, TurnPayload, failure_from_status
from clients.claude_client import ClaudeClient
from clients.codex_agent import codex_failure
from clients.codex_client import CodexClient
from clients.host_tools import create_sdk_mcp_server, definitions, tool
from services.plan_shell import is_plan_shell_read
from tests.fakes import FakeClaudeAgentClient, make_result_message


class TestClientContract:
    def test_inheritance(self) -> None:
        assert inspect.isabstract(AgentClient)
        for implementation in (ClaudeClient, CodexClient):
            assert issubclass(implementation, AgentClient)
            assert not inspect.isabstract(implementation)

    @pytest.mark.parametrize("value,runtime", [("old-session", "claude"), ("codex:new", "codex")])
    def test_reference(self, value: str, runtime: str) -> None:
        reference = SessionRef.parse(value)
        assert reference.runtime == runtime
        assert reference.encode() == value

    @pytest.mark.parametrize("value", ["", "codex:"])
    def test_invalid_reference(self, value: str) -> None:
        with pytest.raises(ValueError):
            SessionRef.parse(value)

    async def test_claude_result_and_stream(self) -> None:
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(content=[TextBlock(text="пояснение")], model="claude"),
                    make_result_message(),
                ]
            ]
        )
        session = AgentSession(client=fake)
        await session.connect()
        result = await session.send_and_collect_text("проверить")
        assert isinstance(result.result, TurnPayload)
        assert result.text == "пояснение"
        assert result.result.result == "пояснение"
        assert result.session_id == "sess-1"
        assert fake.queries == ["проверить"]
        await session.disconnect()

    async def test_old_client_survives_failed_reconnect(self) -> None:
        original = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        replacement = FakeClaudeAgentClient(messages_per_query=[])

        async def fail() -> None:
            raise RuntimeError("ошибка подключения")

        replacement.connect = fail  # type: ignore[method-assign]
        session = AgentSession(client=original)
        await session.connect()
        with pytest.raises(RuntimeError):
            await session.replace_client(replacement)
        assert not original.disconnected
        assert not (await session.send_and_collect_text("продолжить")).is_error
        await session.disconnect()


class TestHostTools:
    async def test_same_handler_for_both_adapters(self) -> None:
        calls = []

        @tool("sum", "Сложить", {"a": int, "b": int})
        async def add(args: dict[str, Any]) -> dict[str, Any]:
            calls.append(args)
            return {"content": [{"type": "text", "text": str(args["a"] + args["b"])}]}

        config = create_sdk_mcp_server("tracker-research", tools=[add])
        (native,) = definitions(config)
        assert native is add
        assert native.schema()["properties"]["a"] == {"type": "integer"}
        assert await native.handler({"a": 19, "b": 23}) == {
            "content": [{"type": "text", "text": "42"}]
        }
        assert calls == [{"a": 19, "b": 23}]


class TestErrors:
    @pytest.mark.parametrize(
        "status,code",
        [
            (401, "authentication_failed"),
            (403, "authentication_failed"),
            (429, "rate_limit"),
            (500, "server_error"),
            (400, "invalid_request"),
        ],
    )
    def test_native_error(self, status: int, code: str) -> None:
        error = codex_failure(
            {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": status}}}
        )
        assert error == failure_from_status(status)
        assert error.code == code


class TestReadClassification:
    @pytest.mark.parametrize(
        "command,allowed",
        [
            ("cat README.md", True),
            ("rg -n 'AgentSession' backend", True),
            ("sed -n '1,100p' README.md", True),
            ("cat README.md; touch hidden", False),
            ("cat $(touch hidden)", False),
            ("rg --pre=evil pattern", False),
            ("sed -n 'e touch hidden' README.md", False),
            ("python -c 'write()'", False),
            ("/tmp/cat README.md", False),
        ],
    )
    def test_read(self, command: str, allowed: bool) -> None:
        assert is_plan_shell_read(command) is allowed


class TestPolicyBridge:
    async def test_token_and_cancellation(self) -> None:
        started = asyncio.Event()
        calls = []

        async def decision(name: str, args: dict[str, Any]) -> ToolDecision:
            calls.append((name, args))
            started.set()
            await asyncio.Event().wait()
            return ToolDecision(True)

        # macOS Unix sockets limit the length of the full pathname.
        with tempfile.TemporaryDirectory(prefix="t127-policy-") as directory:
            server = PolicyServer(Path(directory) / "policy.sock", decision)
            await server.start()
            try:

                async def request(token: str) -> dict[str, Any]:
                    reader, writer = await asyncio.open_unix_connection(str(server.path))
                    writer.write(
                        json.dumps({"token": token, "tool": "Bash", "input": {}}).encode() + b"\n"
                    )
                    await writer.drain()
                    response: dict[str, Any] = json.loads(await reader.readline())
                    writer.close()
                    await writer.wait_closed()
                    return response

                assert (await request("wrong-token"))["allow"] is False
                assert not calls
                pending = asyncio.create_task(request(server.token))
                await asyncio.wait_for(started.wait(), 1)
                await server.cancel_pending()
                assert (await asyncio.wait_for(pending, 1))["allow"] is False
                assert len(calls) == 1
            finally:
                await server.close()
            assert not server.path.exists()


class TestAgentClients:
    @pytest.mark.parametrize("code", ["serverOverloaded", "server_overloaded"])
    def test_codex_overloaded(self, code: str) -> None:
        failure = codex_failure(
            {"codexErrorInfo": code, "message": "Selected model is at capacity"}
        )
        assert failure.code == "server_overloaded"
        assert failure.retryable and failure.scope == "network"
