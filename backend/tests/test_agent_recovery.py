"""
Регрессии общего клиента: владение, восстановление, инструменты и команды.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, create_autospec

import pytest
from claude_agent_sdk import ClaudeAgentOptions, PermissionResultAllow, PermissionResultDeny
from codex_cli_bin import bundled_codex_path  # type: ignore[import-untyped]

from clients.agent_client import AgentClient, ClientCallbacks
from clients.agent_permissions import ToolDecision
from clients.agent_session import AgentSession
from clients.agent_types import (
    AgentError,
    AgentEvent,
    InjectionDeliveryPendingError,
    Runtime,
    SessionRef,
    TurnPayload,
    TurnResult,
)
from clients.claude_agent import InjectionRefusedError, TrackerSdkClient
from clients.codex_agent import CodexRuntime, CodexRuntimeConfig
from clients.codex_client import CodexClient
from clients.codex_prompts import expand_command, workspace_instructions
from clients.host_tools import HostTool, create_sdk_mcp_server
from clients.runtime_factory import RuntimeFactory
from db.models.enums import ReasoningEffort
from prompts.agent import PLAN_ACCEPTED_MESSAGE, PLAN_REVISE_DENIED
from services.chat_generation import output_permission
from services.git_agent import GitPublicationGuard
from services.llm_routing import TurnPlan, TurnRoute
from services.plan_mode import ActiveNodeContext, _PermissionCallback
from services.session_heartbeat import (
    SessionOwnershipLostError,
    _current_lease,
    _SessionLease,
    require_session_owner,
)


@pytest.fixture
def route() -> TurnRoute:
    return TurnRoute(
        account_id=uuid.uuid4(),
        prefix="test",
        model="test-model",
        effort=ReasoningEffort.MEDIUM,
        provider_effort=ReasoningEffort.MEDIUM,
        provider="openai",
    )


@pytest.fixture
def config(tmp_path: Path) -> CodexRuntimeConfig:
    return CodexRuntimeConfig(
        cwd=str(tmp_path),
        config_dir=tmp_path,
        cli_path=None,
        env={},
        authorize=AsyncMock(return_value=ToolDecision(True)),
    )


async def reader_request(runtime: CodexRuntime) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    result: asyncio.Future[dict[str, Any]] = loop.create_future()

    def reader() -> None:
        response = runtime._request("item/tool/call", {"tool": "write", "arguments": {}})
        loop.call_soon_threadsafe(result.set_result, response)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        return await asyncio.wait_for(result, 2)
    finally:
        await asyncio.to_thread(thread.join, 2)


class TestCodexContainerShutdown:
    @pytest.mark.parametrize(
        "responses",
        [
            [(0, b"removed", b"")],
            [(1, b"", b"removal already in progress"), (1, b"", b"No such object: test")],
            [(1, b"", b"removal already in progress"), (0, b"false\n", b"")],
            [(1, b"", b"temporary failure"), (0, b"true\n", b""), (0, b"removed", b"")],
            [TimeoutError(), (1, b"", b"No such container: test")],
        ],
    )
    async def test_confirms_actual_stop(
        self, config: CodexRuntimeConfig, responses: list[Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config.env = {"TRACKER_SESSION_DOCKER_SPEC": json.dumps({"name_prefix": "test-"})}
        runtime = CodexRuntime(config)
        client = Mock()
        runtime._client = client
        runtime._turn_id = "completed-turn"
        command = AsyncMock(side_effect=responses)
        monkeypatch.setattr(runtime, "_container_command", command)
        monkeypatch.setattr("clients.codex_agent.CONTAINER_STOP_RETRY_SECONDS", 0)
        await runtime.close()
        client.close.assert_called_once()
        assert runtime._turn_id is None
        assert command.await_count == len(responses)
        if len(responses) > 1:
            assert command.await_args_list[1].args[0] == "inspect"

    @pytest.mark.parametrize("state", [b"true", b"invalid", None])
    async def test_unconfirmed_stop_fails_and_can_be_retried(
        self, config: CodexRuntimeConfig, state: bytes | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config.env = {"TRACKER_SESSION_DOCKER_SPEC": json.dumps({"name_prefix": "test-"})}
        runtime = CodexRuntime(config)
        runtime._client = Mock()
        command = AsyncMock(
            side_effect=[
                (1, b"", b"daemon error"),
                (0, state, b"") if state is not None else (1, b"", b"Cannot connect to Docker"),
            ]
            * 3
        )
        monkeypatch.setattr(runtime, "_container_command", command)
        monkeypatch.setattr("clients.codex_agent.CONTAINER_STOP_RETRY_SECONDS", 0)
        with pytest.raises(AgentError, match="Не подтверждена остановка"):
            await runtime.close()
        # Повторный close обязан убрать контейнер и после отсоединения SDK-клиента.
        command.side_effect = [(0, b"removed", b"")]
        await runtime.close()
        assert command.await_args is not None
        assert command.await_args.args[0] == "rm"

    async def test_client_failure_still_removes_container(
        self, config: CodexRuntimeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = CodexRuntime(config)
        runtime._client = Mock(close=Mock(side_effect=RuntimeError("close failed")))
        stop = AsyncMock(return_value=False)
        monkeypatch.setattr(runtime, "_stop_container", stop)
        with pytest.raises(RuntimeError, match="close failed"):
            await runtime.close()
        stop.assert_awaited_once()

    @pytest.mark.parametrize("sdk_error", ["timeout", "exception"])
    @pytest.mark.parametrize("confirmed", [True, False])
    async def test_sdk_close_failure_depends_on_actual_container_state(
        self,
        config: CodexRuntimeConfig,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        sdk_error: str,
        confirmed: bool,
    ) -> None:
        runtime = CodexRuntime(config)
        release = threading.Event()

        def close_client() -> None:
            if sdk_error == "timeout":
                release.wait()
            else:
                raise RuntimeError("private-secret")

        runtime._client = Mock(close=close_client)
        runtime._turn_id = "completed-turn"
        stop = (
            AsyncMock(return_value=True)
            if confirmed
            else AsyncMock(side_effect=AgentError("Не подтверждена остановка"))
        )
        monkeypatch.setattr(runtime, "_stop_container", stop)
        monkeypatch.setattr("clients.codex_agent.CLIENT_CLOSE_TIMEOUT_SECONDS", 0.01)
        try:
            if confirmed:
                await runtime.close()
            else:
                with pytest.raises(AgentError, match="Не подтверждена остановка"):
                    await runtime.close()
            assert runtime._turn_id is None
            stop.assert_awaited_once()
            captured = capsys.readouterr()
            assert "private-secret" not in captured.out + captured.err
            assert ("codex_client_close_failed_after_container_stop" in captured.out) is confirmed
        finally:
            release.set()

    async def test_cancellation_is_not_reported_as_success(
        self,
        config: CodexRuntimeConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runtime = CodexRuntime(config)
        runtime._client = Mock(close=Mock(side_effect=asyncio.CancelledError()))
        stop = AsyncMock(return_value=True)
        monkeypatch.setattr(runtime, "_stop_container", stop)
        with pytest.raises(asyncio.CancelledError):
            await runtime.close()
        stop.assert_awaited_once()

    @pytest.mark.parametrize("failure", ["timeout", "cancel"])
    async def test_docker_cli_is_reaped_on_interruption(
        self, config: CodexRuntimeConfig, failure: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = CodexRuntime(config)
        entered = asyncio.Event()

        async def communicate() -> tuple[bytes, bytes]:
            entered.set()
            await asyncio.Event().wait()
            return b"", b""

        proc = Mock(returncode=None)
        calls = 0

        async def communicate_twice() -> tuple[bytes, bytes]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return await communicate()
            return b"", b""

        proc.communicate = AsyncMock(side_effect=communicate_twice)
        monkeypatch.setattr(
            "clients.codex_agent.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)
        )
        monkeypatch.setattr("clients.codex_agent.CONTAINER_STOP_TIMEOUT_SECONDS", 0.02)
        task = asyncio.create_task(runtime._container_command("rm", "-f", "test"))
        await entered.wait()
        if failure == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else TimeoutError):
            await task
        proc.kill.assert_called_once()
        assert proc.communicate.await_count == 2


class TestRequestLifecycle:
    async def test_owner_context(self, config: CodexRuntimeConfig) -> None:
        loop = asyncio.get_running_loop()
        lease = _SessionLease(
            AsyncMock(get=AsyncMock(return_value=None)), uuid.uuid4(), "old", loop.time()
        )
        token = _current_lease.set(lease)
        executed = AsyncMock()

        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            await require_session_owner()
            await executed()
            return {"content": []}

        try:
            with pytest.raises(SessionOwnershipLostError):
                await require_session_owner()
            config.host_tools = {"write": HostTool("write", "Запись", {}, handler)}
            runtime = CodexRuntime(config)
            runtime._loop = loop
            assert not (await reader_request(runtime))["success"]
            executed.assert_not_awaited()
        finally:
            _current_lease.reset(token)

    async def test_timeout_cancels_handler(
        self,
        config: CodexRuntimeConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("clients.codex_agent.POLICY_DEADLINE_SECONDS", 0.02)
        release = asyncio.Event()
        cleaned = asyncio.Event()
        executed = AsyncMock()

        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            try:
                await release.wait()
                await executed()
                return {"content": []}
            finally:
                cleaned.set()

        config.host_tools = {"write": HostTool("write", "Запись", {}, handler)}
        runtime = CodexRuntime(config)
        runtime._loop = asyncio.get_running_loop()
        result = await reader_request(runtime)
        assert not result["success"]
        assert "время" in result["contentItems"][0]["text"]
        assert "отменён" not in result["contentItems"][0]["text"]
        await asyncio.wait_for(cleaned.wait(), 1)
        await runtime.close()
        release.set()
        executed.assert_not_awaited()
        assert not runtime._request_tasks

    async def test_host_authorization(self, config: CodexRuntimeConfig) -> None:
        config.authorize = AsyncMock(return_value=ToolDecision(False))
        handler = AsyncMock(return_value={"content": []})
        config.host_tools = {"write": HostTool("write", "Запись", {}, handler)}
        runtime = CodexRuntime(config)
        result = await runtime._handle_request("item/tool/call", {"tool": "write", "arguments": {}})
        assert not result["success"]
        handler.assert_not_awaited()


class TestHostToolFailures:
    @pytest.mark.parametrize("closing", [False, True])
    def test_runtime_unavailable(self, config: CodexRuntimeConfig, closing: bool) -> None:
        runtime = CodexRuntime(config)
        runtime._closing = closing
        result = runtime._request("item/tool/call", {"tool": "write", "arguments": {}})
        assert not result["success"]
        text = result["contentItems"][0]["text"]
        assert ("отменён" in text) if closing else ("ещё не готов" in text)

    @pytest.mark.parametrize("arguments", [{}, {"scope": "private-secret"}, []])
    async def test_invalid_arguments(
        self, config: CodexRuntimeConfig, arguments: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        handler = AsyncMock()
        config.host_tools = {
            "write": HostTool(
                "write",
                "Проверка",
                {
                    "type": "object",
                    "properties": {"scope": {"enum": ["full", "targeted"]}},
                    "required": ["scope"],
                    "additionalProperties": False,
                },
                handler,
            )
        }
        runtime = CodexRuntime(config)
        result = await runtime._handle_request(
            "item/tool/call", {"tool": "write", "arguments": arguments}
        )
        assert not result["success"]
        text = result["contentItems"][0]["text"]
        assert "прерван" not in text and "отменён" not in text
        assert "private-secret" not in text
        assert "scope" in text if isinstance(arguments, dict) else "объектом" in text
        handler.assert_not_awaited()
        captured = capsys.readouterr()
        assert "private-secret" not in captured.out + captured.err

    async def test_safe_error_reference(
        self, config: CodexRuntimeConfig, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config.host_tools = {
            "write": HostTool(
                "write", "Проверка", {}, AsyncMock(side_effect=RuntimeError("private-secret"))
            )
        }
        runtime = CodexRuntime(config)
        runtime._loop = asyncio.get_running_loop()
        result = await reader_request(runtime)
        assert not result["success"]
        text = result["contentItems"][0]["text"]
        assert "RuntimeError" in text and "Код:" in text
        assert "private-secret" not in text
        assert "прерван" not in text and "отменён" not in text
        captured = capsys.readouterr()
        assert "private-secret" not in captured.out + captured.err
        assert "codex_tool_failed" in captured.out
        await runtime.close()

    async def test_cancellation(self, config: CodexRuntimeConfig) -> None:
        entered, cleaned = asyncio.Event(), asyncio.Event()

        async def handler(arguments: dict[str, Any]) -> dict[str, Any]:
            entered.set()
            try:
                await asyncio.Event().wait()
                return {"content": []}
            finally:
                cleaned.set()

        config.host_tools = {"write": HostTool("write", "Проверка", {}, handler)}
        runtime = CodexRuntime(config)
        runtime._loop = asyncio.get_running_loop()
        pending = asyncio.create_task(reader_request(runtime))
        await asyncio.wait_for(entered.wait(), 1)
        await runtime.interrupt()
        result = await pending
        assert not result["success"]
        assert "отменён" in result["contentItems"][0]["text"]
        assert cleaned.is_set()
        assert not runtime._requests and not runtime._request_tasks
        await runtime.close()


class TestSessionRecovery:
    @pytest.mark.parametrize("runtime_name", ["claude", "codex"])
    async def test_handoff_order(
        self,
        tmp_path: Path,
        route: TurnRoute,
        runtime_name: Runtime,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        previous: Runtime = "codex" if runtime_name == "claude" else "claude"
        route = TurnRoute(
            account_id=route.account_id,
            prefix=route.prefix,
            model=route.model,
            effort=route.effort,
            provider_effort=route.provider_effort,
            provider="anthropic" if runtime_name == "claude" else "openai",
        )
        options = ClaudeAgentOptions(cwd=str(tmp_path), env={"CLAUDE_CONFIG_DIR": str(tmp_path)})
        events: list[str] = []
        router = Mock()
        router.plan_turn = AsyncMock(return_value=TurnPlan(route, route))

        async def publish(*args: Any, **kwargs: Any) -> None:
            events.append("route")

        router.prepare_handoff = publish
        router.finish_compaction = AsyncMock()
        session = AgentSession(
            client=TrackerSdkClient(options=options),
            router=router,
            handoff_context="Цель: сохранить изменения",
        )
        old = create_autospec(AgentClient, instance=True)
        old.session_ref = SessionRef(previous, "old")
        session._client = old
        target = create_autospec(AgentClient, instance=True)
        target.session_ref = SessionRef(runtime_name, "new")

        async def connect() -> None:
            events.append("connect")

        async def mode(value: str) -> None:
            assert "connect" in events
            events.append("mode")

        async def run(prompt: str, **kwargs: Any) -> TurnResult:
            assert events[:3] == ["route", "connect", "mode"]
            if "context transfer" in prompt:
                assert "Цель: сохранить изменения" in prompt
            return TurnResult("Сводка", TurnPayload(session_id=target.session_ref.encode()))

        target.connect.side_effect = connect
        target.set_permission_mode.side_effect = mode
        target.run.side_effect = run
        monkeypatch.setattr(session._factory, "create", Mock(return_value=target))
        result = await session.send_and_collect_text("Продолжить")
        assert not result.is_error
        old.disconnect.assert_awaited_once()
        target.compact.assert_awaited_once()

    async def test_handoff_failure(
        self, tmp_path: Path, route: TurnRoute, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        options = ClaudeAgentOptions(cwd=str(tmp_path), env={"CLAUDE_CONFIG_DIR": str(tmp_path)})
        router = Mock(report_error=AsyncMock(return_value=True))
        session = AgentSession(
            client=TrackerSdkClient(options=options), router=router, handoff_context="История"
        )
        old = create_autospec(AgentClient, instance=True)
        old.session_ref = SessionRef("claude", "old")
        target = create_autospec(AgentClient, instance=True)
        target.run.return_value = TurnResult(
            "",
            TurnPayload(session_id="codex:failed", is_error=True, api_error_status=429),
            assistant_error="rate_limit",
        )
        session._client = old
        monkeypatch.setattr(session._factory, "create", Mock(return_value=target))
        failed = await session._switch("codex", route)
        assert failed is not None and failed.is_error and failed.account_transient
        assert session.session_id == "old"
        old.disconnect.assert_not_awaited()
        target.disconnect.assert_awaited_once()
        router.report_error.assert_awaited_once_with(route, "rate_limit")

    def test_fork_checkpoint(self, tmp_path: Path) -> None:
        checkpoint = tmp_path / "tracker-session.json"
        original = json.dumps({"requested": "parent", "active": "parent", "context": "История"})
        checkpoint.write_text(original)
        options = ClaudeAgentOptions(
            resume="parent",
            fork_session=True,
            cwd=str(tmp_path),
            env={"CLAUDE_CONFIG_DIR": str(tmp_path)},
        )
        fork = AgentSession(client=TrackerSdkClient(options=options))
        fork._ref = SessionRef("claude", "fork")
        fork._save_checkpoint()
        assert checkpoint.read_text() == original
        options.fork_session = False
        parent = AgentSession(client=TrackerSdkClient(options=options))
        assert parent.session_id == "parent"


class TestChatKnowledgeUpgrade:
    @pytest.mark.parametrize("failed", [False, True])
    async def test_old_codex_session_gets_tools_with_context_handoff(
        self, tmp_path: Path, route: TurnRoute, monkeypatch: pytest.MonkeyPatch, failed: bool
    ) -> None:
        checkpoint = tmp_path / "tracker-session.json"
        checkpoint.write_text(
            json.dumps(
                {
                    "requested": "codex:old",
                    "active": "codex:old",
                    "context": "Сохранённая история",
                }
            )
        )
        options = ClaudeAgentOptions(
            resume="codex:old",
            cwd=str(tmp_path),
            env={"CLAUDE_CONFIG_DIR": str(tmp_path)},
            mcp_servers={
                "tracker-knowledge": create_sdk_mcp_server(
                    name="tracker-knowledge", tools=[HostTool("write", "Save", {}, AsyncMock())]
                )
            },
        )
        session = AgentSession(
            client=TrackerSdkClient(options=options),
            handoff_context="История чата",
            required_mcp_servers=("tracker-knowledge",),
        )
        old = create_autospec(AgentClient, instance=True)
        old.session_ref = SessionRef("codex", "old")
        target = create_autospec(AgentClient, instance=True)
        target.session_ref = SessionRef("codex", "new")
        summary = TurnResult("Сводка", TurnPayload(session_id="codex:new", is_error=failed))
        target.run.side_effect = [
            summary,
            TurnResult("Сохранено", TurnPayload(session_id="codex:new")),
        ]
        session._client = old
        factory = Mock(return_value=target)
        monkeypatch.setattr(session._factory, "create", factory)
        result = await session.send_and_collect_text("Сохрани правило", route=route)
        factory.assert_called_once_with("codex")
        assert "Сохранённая история" in target.run.call_args_list[0].args[0]
        if failed:
            assert result.is_error and session._needs_tools_refresh
            old.disconnect.assert_not_awaited()
            assert json.loads(checkpoint.read_text())["active"] == "codex:old"
            return
        assert result.text == "Сохранено" and not session._needs_tools_refresh
        assert target.run.call_args_list[1].args[0] == "Сохрани правило"
        target.compact.assert_not_awaited()
        old.disconnect.assert_awaited_once()
        saved = json.loads(checkpoint.read_text())
        assert saved["mcp_servers"] == ["tracker-knowledge"]
        assert saved["active"] == "codex:new"
        options.resume = "codex:new"
        resumed = AgentSession(
            client=TrackerSdkClient(options=options), required_mcp_servers=("tracker-knowledge",)
        )
        assert not resumed._needs_tools_refresh


class TestCodexResults:
    async def test_overload_preserves_provider_message(
        self, config: CodexRuntimeConfig, route: TurnRoute, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = CodexClient(config, ClientCallbacks())
        monkeypatch.setattr(client, "connect", AsyncMock())
        client.runtime.native_id = "native"

        async def events(*args: Any, **kwargs: Any) -> AsyncIterator[AgentEvent]:
            yield AgentEvent(
                kind="turn/completed",
                turn_id="turn",
                event_id="end",
                payload={
                    "turn": {
                        "status": "failed",
                        "error": {
                            "message": (
                                "Selected model is at capacity. Please try a different model."
                            ),
                            "codexErrorInfo": "serverOverloaded",
                        },
                    }
                },
            )

        monkeypatch.setattr(client.runtime, "events", events)
        result = await client.run("Запрос", route=route)
        assert result.is_error
        assert result.assistant_error == "server_overloaded"
        assert result.result.result == (
            "Selected model is at capacity. Please try a different model."
        )

    async def test_internal_retry_progress(
        self, config: CodexRuntimeConfig, route: TurnRoute, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        activity = AsyncMock()
        client = CodexClient(config, ClientCallbacks(activity=activity))
        monkeypatch.setattr(client, "connect", AsyncMock())
        client.runtime.native_id = "native"

        async def events(*args: Any, **kwargs: Any) -> AsyncIterator[AgentEvent]:
            for i in range(2):
                yield AgentEvent(
                    kind="error",
                    turn_id="turn",
                    event_id=f"error-{i}",
                    payload={
                        "willRetry": True,
                        "error": {
                            "message": "Selected model is at capacity.",
                            "codexErrorInfo": "serverOverloaded",
                        },
                    },
                )
            yield AgentEvent(
                kind="turn/completed",
                turn_id="turn",
                event_id="end",
                payload={"turn": {"status": "completed"}},
            )

        monkeypatch.setattr(client.runtime, "events", events)
        result = await client.run("Запрос", route=route)
        assert not result.is_error
        assert result.assistant_error is None
        retries = [
            call.args[0]
            for call in activity.await_args_list
            if call.args[0]["summary"].startswith("Повтор запроса Codex")
        ]
        assert [event["summary"] for event in retries] == [
            "Повтор запроса Codex: 1",
            "Повтор запроса Codex: 2",
        ]
        assert all(event["details"] == "Selected model is at capacity." for event in retries)

    async def test_empty_compact(
        self, config: CodexRuntimeConfig, route: TurnRoute, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = CodexClient(config, ClientCallbacks())
        monkeypatch.setattr(client, "connect", AsyncMock())

        open_thread = AsyncMock()
        monkeypatch.setattr(client.runtime, "open_thread", open_thread)
        client.runtime._client = Mock()
        result = await client.run("/compact", route=route)
        assert not result.is_error
        assert not result.session_id
        assert client.session_ref is None
        open_thread.assert_not_awaited()
        client.runtime._client.thread_read.assert_not_called()

    async def test_new_native_compact(self, config: CodexRuntimeConfig) -> None:
        runtime = CodexRuntime(config)
        runtime.native_id = "new"
        runtime._client = Mock()
        await runtime.compact()
        runtime._client.thread_read.assert_not_called()
        runtime._client.thread_compact.assert_not_called()

    @pytest.mark.parametrize("failed", [False, True])
    async def test_publication(
        self,
        config: CodexRuntimeConfig,
        route: TurnRoute,
        failed: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        guard = GitPublicationGuard()
        client = CodexClient(config, ClientCallbacks(publication_guard=guard))
        monkeypatch.setattr(client, "connect", AsyncMock())
        client.runtime.native_id = "native"
        item = {
            "id": "push",
            "type": "dynamicToolCall",
            "tool": "mcp__tracker-git__push",
            "arguments": {"repository_id": str(uuid.uuid4())},
        }
        payload = {"status": "error" if failed else "passed", "error": "Отказ" if failed else None}

        async def events(*args: Any, **kwargs: Any) -> AsyncIterator[AgentEvent]:
            yield AgentEvent(
                kind="item/started", turn_id="turn", event_id="start", payload={"item": item}
            )
            yield AgentEvent(
                kind="item/completed",
                turn_id="turn",
                event_id="finish",
                payload={
                    "item": {
                        **item,
                        "status": "completed",
                        "success": not failed,
                        "contentItems": [{"type": "inputText", "text": json.dumps(payload)}],
                    }
                },
            )
            yield AgentEvent(
                kind="turn/completed",
                turn_id="turn",
                event_id="end",
                payload={"turn": {"status": "completed"}},
            )

        monkeypatch.setattr(client.runtime, "events", events)
        await client.run("Публикация", route=route)
        assert bool(guard.error()) is failed

    @pytest.mark.parametrize("received", [False, True])
    async def test_injection_history(
        self, config: CodexRuntimeConfig, received: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        observer = Mock(taken=AsyncMock(), returned=AsyncMock())
        client = CodexClient(config, ClientCallbacks(injection_observer=observer))
        client._injections.add("message")
        monkeypatch.setattr(
            client.runtime,
            "received_messages",
            AsyncMock(return_value={"message"} if received else set()),
        )
        assert await client.reconcile_injections({"message"})
        (observer.taken if received else observer.returned).assert_awaited_once_with("message")
        (observer.returned if received else observer.taken).assert_not_awaited()
        assert not client._injections

    async def test_injection_after_turn_is_safe_to_queue(self, config: CodexRuntimeConfig) -> None:
        client = CodexClient(config, ClientCallbacks())
        with pytest.raises(InjectionRefusedError) as error:
            await client.inject_prompt("Уточнение", "message")
        assert error.value.reason == "no_turn"
        assert not client._injections

    async def test_lost_injection_ack(
        self, config: CodexRuntimeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = CodexClient(config, ClientCallbacks())
        client._running = True
        monkeypatch.setattr(
            client.runtime, "steer", AsyncMock(side_effect=OSError("connection lost"))
        )
        with pytest.raises(InjectionDeliveryPendingError):
            await client.inject_prompt("Уточнение", "message")
        assert client._injections == {"message"}

    async def test_unknown_delivery(
        self, config: CodexRuntimeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        observer = Mock(taken=AsyncMock(), returned=AsyncMock())
        client = CodexClient(config, ClientCallbacks(injection_observer=observer))
        monkeypatch.setattr(
            client.runtime,
            "received_messages",
            AsyncMock(side_effect=AgentError("История недоступна")),
        )
        with pytest.raises(AgentError):
            await client.reconcile_injections({"message"})
        observer.taken.assert_not_awaited()
        observer.returned.assert_not_awaited()
        assert client._injections == {"message"}


class TestCodexPolicy:
    @pytest.mark.parametrize(
        "name,args,allowed,approval_requested",
        [
            ("exec_command", {"cmd": "cat README.md"}, True, False),
            ("view_image", {"path": "screenshots/banner.png"}, True, False),
            ("Bash", {"command": "touch file"}, False, True),
            ("apply_patch", {"input": "*** Add File: file\n+text"}, False, False),
            ("write_stdin", {"chars": "cat README.md"}, False, False),
        ],
    )
    async def test_plan_permissions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        name: str,
        args: dict[str, Any],
        allowed: bool,
        approval_requested: bool,
    ) -> None:
        context = ActiveNodeContext(task_id=uuid.uuid4(), node_log_id=uuid.uuid4(), plan_mode=True)
        callback = _PermissionCallback(context, Mock(), Mock(), None)
        approval = AsyncMock(return_value=PermissionResultDeny(message="Пользователь отказал"))
        monkeypatch.setattr(_PermissionCallback, "_approve_action", approval)
        options = ClaudeAgentOptions(cwd=str(tmp_path), can_use_tool=callback.can_use_tool)
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        assert (await factory.authorize(name, args)).allow is allowed
        if approval_requested:
            approval.assert_awaited_once_with(name, args)
        else:
            approval.assert_not_awaited()
        approval.reset_mock()
        context.plan_accepted = True
        assert not (await factory.authorize(name, args)).allow
        approval.assert_not_awaited()

    @pytest.mark.parametrize("allowed", [False, True])
    async def test_image_uses_read_permission(self, tmp_path: Path, allowed: bool) -> None:
        callback = AsyncMock(
            return_value=PermissionResultAllow()
            if allowed
            else PermissionResultDeny(message="Нет доступа")
        )
        options = ClaudeAgentOptions(cwd=str(tmp_path), can_use_tool=callback)
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        args = {"path": "incoming/banner.png"}
        decision = await factory.authorize("view_image", args)
        assert decision.allow is allowed
        assert decision.updated_input is None
        callback.assert_awaited_once()
        assert callback.call_args.args[:2] == (
            "Read",
            {"path": "incoming/banner.png", "file_path": "incoming/banner.png"},
        )
        assert args == {"path": "incoming/banner.png"}
        factory.context_only = True
        assert not (await factory.authorize("view_image", args)).allow

    @pytest.mark.parametrize("allowed", [False, True])
    async def test_image_uses_read_allowlist(self, allowed: bool) -> None:
        options = ClaudeAgentOptions(allowed_tools=["Read"] if allowed else [])
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        assert (await factory.authorize("view_image", {"path": "banner.png"})).allow is allowed

    @pytest.mark.parametrize(
        "mutation,allowed",
        [
            ("", True),
            ("\nPATCH\ntouch secret", False),
        ],
    )
    async def test_chat_patch(self, tmp_path: Path, mutation: str, allowed: bool) -> None:
        output = tmp_path / "output"
        output.mkdir()
        options = ClaudeAgentOptions(
            cwd=str(tmp_path), can_use_tool=output_permission(output, tmp_path)
        )
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        command = (
            "apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: output/result.md\n+text"
            + mutation
            + "\n*** End Patch\nPATCH"
        )
        assert (await factory.authorize("Bash", {"command": command})).allow is allowed
        escaped = command.replace("output/result.md", "../secret")
        assert not (await factory.authorize("Bash", {"command": escaped})).allow


class TestCodexPrompts:
    def test_project_instructions(self, tmp_path: Path) -> None:
        (tmp_path / "CLAUDE.md").write_text("Правила проекта")
        assert "Правила проекта" in workspace_instructions(tmp_path)

    def test_command_arguments(self, tmp_path: Path) -> None:
        commands = tmp_path / ".claude/commands"
        commands.mkdir(parents=True)
        (commands / "review.md").write_text(
            "---\ndescription: Проверка\n---\nПроверь $1: $ARGUMENTS"
        )
        assert (
            expand_command('/review "file with space"', tmp_path)
            == 'Проверь file with space: "file with space"'
        )

    @pytest.mark.parametrize("prompt", ["/unknown", "/compact focus", "/../secret"])
    def test_unsupported(self, tmp_path: Path, prompt: str) -> None:
        with pytest.raises(AgentError) as error:
            expand_command(prompt, tmp_path)
        assert not error.value.failure.retryable

    def test_symlink_escape(self, tmp_path: Path) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        (tmp_path / "private").write_text("Секрет")
        (root / "CLAUDE.md").symlink_to(tmp_path / "private")
        with pytest.raises(AgentError):
            workspace_instructions(root)


@pytest.mark.parametrize("replace_directory", [False, True])
def test_instruction_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_directory: bool
) -> None:
    root = tmp_path / "workspace"
    commands = root / ".claude/commands"
    commands.mkdir(parents=True)
    (commands / "review.md").write_text("Правила")
    private = tmp_path / "private"
    private.mkdir()
    (private / "review.md").write_text("Секрет")
    original_open = os.open
    replaced = False

    def racing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal replaced
        target = "commands" if replace_directory else "review.md"
        if path == target and not replaced:
            replaced = True
            if replace_directory:
                commands.rename(root / ".claude/old-commands")
                commands.symlink_to(private, target_is_directory=True)
            else:
                (commands / "review.md").unlink()
                (commands / "review.md").symlink_to(private / "review.md")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(AgentError, match="безопасно"):
        expand_command("/review", root)
    assert replaced


class TestCodexMcpHeaders:
    async def test_real_cli_preserves_authorization_and_isolation_header_names(
        self, config: CodexRuntimeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # AF_UNIX на macOS ограничивает длину пути сокета политики.
        with tempfile.TemporaryDirectory(prefix="tracker-mcp-", dir="/tmp") as directory:
            config.config_dir = Path(directory)
            config.env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}
            config.mcp_servers = {
                "qa-probe": {
                    "type": "http",
                    "url": "http://127.0.0.1:1/mcp",
                    "headers": {
                        "Authorization": "Bearer test-only-127",
                        "X-Api-Key": "test-key-127",
                        "X-Tracker-Isolation-Path": "/workspace/task/.mcp/qa-probe",
                    },
                },
            }
            sdk = Mock()
            monkeypatch.setattr("clients.codex_agent.CodexSdkClient", sdk)
            runtime = CodexRuntime(config)
            try:
                await runtime.connect()
                settings = sdk.call_args.args[0]
                args = [str(bundled_codex_path())]
                for override in settings.config_overrides:
                    args.extend(["-c", override])
                    assert "test-only-127" not in override and "test-key-127" not in override
                args.extend(["mcp", "get", "qa-probe", "--json"])
                result = await asyncio.to_thread(
                    subprocess.run,
                    args,
                    check=True,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "PATH": "", "CODEX_HOME": settings.env["CODEX_HOME"]},
                )
                transport = json.loads(result.stdout)["transport"]
                mapped = transport["env_http_headers"]
                assert set(mapped) == {"Authorization", "X-Api-Key", "X-Tracker-Isolation-Path"}
                assert settings.env[mapped["Authorization"]] == "Bearer test-only-127"
                assert settings.env[mapped["X-Api-Key"]] == "test-key-127"
                assert settings.env[mapped["X-Tracker-Isolation-Path"]] == (
                    "/workspace/task/.mcp/qa-probe"
                )
            finally:
                await runtime.close()


class TestCodexToolNames:
    @pytest.mark.parametrize("accepted", [True, False])
    async def test_plan_decision_is_not_a_tool_failure(self, accepted: bool) -> None:
        message = PLAN_ACCEPTED_MESSAGE if accepted else PLAN_REVISE_DENIED
        callback = AsyncMock(return_value=PermissionResultDeny(message=message, interrupt=accepted))
        factory = RuntimeFactory(
            TrackerSdkClient(options=ClaudeAgentOptions(can_use_tool=callback)), ClientCallbacks()
        )
        result = await factory._tracker_tools()["tracker_submit_plan"].handler({"plan": "План"})
        assert result["is_error"] is not accepted
        assert result["content"] == [{"type": "text", "text": message}]
        assert callback.call_args.args[0] == "ExitPlanMode"

    async def test_real_cli_accepts_tracker_tools(self) -> None:
        # Реальный App Server проверяет dynamicTools при thread/start, без хода модели.
        with tempfile.TemporaryDirectory(prefix="tracker-codex-", dir="/tmp") as directory:
            config = CodexRuntimeConfig(
                cwd=directory,
                config_dir=Path(directory),
                cli_path=None,
                env={
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
                    "ANTHROPIC_AUTH_TOKEN": "test",
                },
                authorize=AsyncMock(return_value=ToolDecision(True)),
                host_tools={
                    "mcp__tracker-tests__profiles": HostTool(
                        "profiles", "Профили", {}, AsyncMock()
                    ),
                    "mcp__tracker-git__push": HostTool("push", "Push", {}, AsyncMock()),
                },
            )
            runtime = CodexRuntime(config)
            try:
                async with asyncio.timeout(30):
                    await runtime.open_thread(model="test-model")
                assert runtime.native_id
            finally:
                await runtime.close()

    async def test_native_registration_and_dispatch(
        self, config: CodexRuntimeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        name = "mcp__tracker-tests__profiles"
        handler = AsyncMock(return_value={"content": [{"type": "text", "text": "готово"}]})
        config.host_tools[name] = HostTool("profiles", "Профили", {}, handler)
        config.instructions = f"Вызови {name}"
        authorize = AsyncMock(return_value=ToolDecision(True))
        config.authorize = authorize
        runtime = CodexRuntime(config)
        native = Mock()
        native.thread_start.return_value = Mock(thread=Mock(id="native"))
        runtime._client = native
        monkeypatch.setattr(runtime, "connect", AsyncMock())

        await runtime.open_thread(model="test")
        options = native.thread_start.call_args.args[0]
        wire = options["dynamicTools"][0]["name"]
        assert wire == "tracker_mcp__tracker-tests__profiles"
        assert not wire.startswith("mcp__")
        assert options["developerInstructions"].startswith(f"Вызови {wire}")
        assert f"{name} -> {wire}" in options["developerInstructions"]
        assert runtime._wire_text(f"{name} {name}_other") == f"{wire} {name}_other"
        assert (await runtime._authorize_hook(wire, {})).allow
        response = await runtime._handle_request("item/tool/call", {"tool": wire, "arguments": {}})
        assert response["success"]
        authorize.assert_awaited_once_with(name, {})
        handler.assert_awaited_once_with({})

        async def stream(turn_id: str) -> AsyncIterator[AgentEvent]:
            yield AgentEvent(kind="turn/completed", turn_id=turn_id, event_id="done", payload={})

        native.turn_start.return_value = Mock(turn=Mock(id="turn"))
        monkeypatch.setattr(runtime, "_stream", stream)
        async for _ in runtime.events(f"Вызови {name}", model="test", effort="low", mode=None):
            pass
        assert native.turn_start.call_args.args[1] == [{"type": "text", "text": f"Вызови {name}"}]

    async def test_alias_does_not_bypass_denial(self, config: CodexRuntimeConfig) -> None:
        handler = AsyncMock()
        config.host_tools["mcp__tracker-git__push"] = HostTool("push", "Push", {}, handler)
        config.authorize = AsyncMock(return_value=ToolDecision(False, "Запрещено"))
        runtime = CodexRuntime(config)
        response = await runtime._handle_request(
            "item/tool/call", {"tool": "tracker_mcp__tracker-git__push", "arguments": {}}
        )
        assert not response["success"]
        config.authorize.assert_awaited_once_with("mcp__tracker-git__push", {})
        handler.assert_not_awaited()

    async def test_activity_keeps_publication_tool_name(self, config: CodexRuntimeConfig) -> None:
        config.host_tools["mcp__tracker-git__push"] = HostTool("push", "Push", {}, AsyncMock())
        runtime = CodexRuntime(config)
        runtime._client = Mock()
        runtime._client.next_turn_notification.side_effect = [
            SimpleNamespace(
                method="item/started",
                payload=SimpleNamespace(
                    params={
                        "item": {
                            "type": "dynamicToolCall",
                            "id": "call",
                            "tool": "tracker_mcp__tracker-git__push",
                        }
                    }
                ),
            ),
            SimpleNamespace(
                method="turn/completed",
                payload=SimpleNamespace(params={"turn": {"status": "completed"}}),
            ),
        ]
        events = [event async for event in runtime._stream("turn")]
        assert events[0].payload["item"]["tool"] == "mcp__tracker-git__push"


class TestCodexDocuments:
    async def test_tool_text_is_unchanged(self, config: CodexRuntimeConfig) -> None:
        text = 'Документ\n{"tool": "mcp__tracker-knowledge__write", "value": "текст"}'
        config.host_tools["mcp__tracker-knowledge__write"] = HostTool(
            "write",
            "Write",
            {},
            AsyncMock(return_value={"content": [{"type": "text", "text": text}]}),
        )
        config.authorize = AsyncMock(return_value=ToolDecision(True))
        runtime = CodexRuntime(config)
        response = await runtime._handle_request(
            "item/tool/call", {"tool": "tracker_mcp__tracker-knowledge__write", "arguments": {}}
        )
        assert response == {"success": True, "contentItems": [{"type": "inputText", "text": text}]}
