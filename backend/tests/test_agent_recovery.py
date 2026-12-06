"""
Регрессии общего клиента: владение, восстановление, инструменты и команды.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, create_autospec

import pytest
from claude_agent_sdk import ClaudeAgentOptions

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
from clients.claude_agent import TrackerSdkClient
from clients.codex_agent import CodexRuntime, CodexRuntimeConfig
from clients.codex_client import CodexClient
from clients.codex_prompts import expand_command, workspace_instructions
from clients.host_tools import HostTool
from clients.runtime_factory import RuntimeFactory
from db.models.enums import ReasoningEffort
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
        assert not (await reader_request(runtime))["success"]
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


class TestCodexResults:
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
        "name,args,allowed",
        [
            ("exec_command", {"cmd": "cat README.md"}, True),
            ("Bash", {"command": "touch file"}, False),
            ("apply_patch", {"input": "*** Add File: file\n+text"}, False),
            ("write_stdin", {"chars": "cat README.md"}, False),
        ],
    )
    async def test_plan_permissions(
        self, tmp_path: Path, name: str, args: dict[str, Any], allowed: bool
    ) -> None:
        context = ActiveNodeContext(task_id=uuid.uuid4(), node_log_id=uuid.uuid4(), plan_mode=True)
        callback = _PermissionCallback(context, Mock(), Mock(), None)
        options = ClaudeAgentOptions(cwd=str(tmp_path), can_use_tool=callback.can_use_tool)
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        assert (await factory.authorize(name, args)).allow is allowed
        context.plan_accepted = True
        assert not (await factory.authorize(name, args)).allow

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
