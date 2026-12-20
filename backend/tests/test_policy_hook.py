"""
Контракт обязательного hook Codex: разрешение, отказ и недоступность политики.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import ClaudeAgentOptions, PermissionResultDeny

from clients.agent_client import ClientCallbacks
from clients.agent_permissions import PolicyServer, ToolDecision
from clients.claude_agent import TrackerSdkClient
from clients.runtime_factory import RuntimeFactory
from services.chat_generation import output_permission
from services.plan_mode import _PermissionCallback

HOOK = Path(__file__).resolve().parents[2] / "runners/tracker-session/policy_hook.py"


@pytest.fixture
def socket_path() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="t127-hook-") as directory:
        yield Path(directory) / "policy.sock"


async def invoke_hook(
    path: Path, token: str, *, tool: str = "Bash", arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(HOOK),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"TRACKER_POLICY_SOCKET": str(path), "TRACKER_POLICY_TOKEN": token},
    )
    stdout, stderr = await asyncio.wait_for(
        proc.communicate(
            json.dumps(
                {
                    "tool_name": tool,
                    "tool_input": arguments if arguments is not None else {"command": "pwd"},
                }
            ).encode()
        ),
        timeout=3,
    )
    assert proc.returncode == 0, stderr
    result: dict[str, Any] = json.loads(stdout)
    return result


class TestPolicyHook:
    @pytest.mark.parametrize("allow", [False, True])
    async def test_decision(self, socket_path: Path, allow: bool) -> None:
        callback = AsyncMock(return_value=ToolDecision(allow, "Решение политики"))
        server = PolicyServer(socket_path, callback)
        await server.start()
        try:
            result = await invoke_hook(socket_path, server.token)
            if allow:
                assert result == {}
            else:
                assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
            callback.assert_awaited_once_with("Bash", {"command": "pwd"})
        finally:
            await server.close()

    async def test_unavailable_policy(self, socket_path: Path) -> None:
        result = await invoke_hook(socket_path, "synthetic-token")
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestChatImagePolicy:
    @pytest.mark.parametrize(
        "tool,arguments,allowed",
        [
            ("view_image", {"path": "incoming/screenshot.jpg"}, True),
            ("write_stdin", {"session_id": 1, "chars": ""}, True),
            ("write_stdin", {"session_id": 1, "chars": "answer\n"}, True),
            ("Read", {"file_path": "incoming/screenshot.jpg"}, True),
            ("Write", {"file_path": "output/result.txt"}, True),
            ("Write", {"file_path": "incoming/result.txt"}, False),
            ("unknown_tool", {}, False),
        ],
    )
    async def test_real_hook_and_chat_callback(
        self,
        *,
        socket_path: Path,
        tmp_path: Path,
        tool: str,
        arguments: dict[str, Any],
        allowed: bool,
    ) -> None:
        output = tmp_path / "output"
        output.mkdir()
        options = ClaudeAgentOptions(
            cwd=str(tmp_path), can_use_tool=output_permission(output, tmp_path)
        )
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        server = PolicyServer(socket_path, factory.authorize)
        await server.start()
        try:
            result = await invoke_hook(socket_path, server.token, tool=tool, arguments=arguments)
            if allowed:
                assert result == {}
            else:
                assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        finally:
            await server.close()


class TestPlanningPolicyHook:
    async def test_git_read_retry_without_question(
        self,
        socket_path: Path,
        planning_permissions: _PermissionCallback,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        approval = AsyncMock()
        monkeypatch.setattr(_PermissionCallback, "_approve_action", approval)
        factory = RuntimeFactory(
            TrackerSdkClient(
                options=ClaudeAgentOptions(can_use_tool=planning_permissions.can_use_tool)
            ),
            ClientCallbacks(),
        )
        server = PolicyServer(socket_path, factory.authorize)
        await server.start()
        try:
            result = await invoke_hook(
                socket_path,
                server.token,
                tool="exec_command",
                arguments={"cmd": "git status --short; cat README.md; command -v go"},
            )
            denial = result["hookSpecificOutput"]
            assert denial["permissionDecision"] == "deny"
            suggested = denial["permissionDecisionReason"].split("\n", 1)[1]
            retry = await invoke_hook(
                socket_path, server.token, tool="exec_command", arguments={"cmd": suggested}
            )
            assert retry == {}
            approval.assert_not_awaited()
        finally:
            await server.close()

    @pytest.mark.parametrize(
        ("tool", "arguments", "allowed"),
        [
            ("exec_command", {"cmd": "rg --files .; sed -n '1,100p' README.md"}, True),
            ("exec_command", {"cmd": "rg -n 'def .*' ."}, True),
            ("exec_command", {"cmd": "find . -name '*.py' -print"}, True),
            (
                "exec_command",
                {
                    "cmd": "git --no-pager --no-optional-locks -c core.fsmonitor=false "
                    "diff -- README.md --no-ext-diff --no-textconv"
                },
                False,
            ),
            ("mcp__atlassian__confluence_get_page", {"page_id": "1"}, True),
            ("mcp__tracker-knowledge__read", {"entry_id": "1"}, True),
            ("write_stdin", {"session_id": 1, "chars": ""}, True),
            ("write_stdin", {"session_id": 1, "chars": "rg --files"}, False),
            ("exec_command", {"cmd": "sed -n '1p' -f commands README.md"}, False),
            ("mcp__tracker-knowledge__write", {}, False),
            ("mcp__unknown__read", {}, False),
        ],
    )
    async def test_real_hook(
        self,
        *,
        socket_path: Path,
        planning_permissions: _PermissionCallback,
        monkeypatch: pytest.MonkeyPatch,
        tool: str,
        arguments: dict[str, Any],
        allowed: bool,
    ) -> None:
        monkeypatch.setattr(
            _PermissionCallback,
            "_approve_action",
            AsyncMock(return_value=PermissionResultDeny(message="Пользователь отказал")),
        )
        factory = RuntimeFactory(
            TrackerSdkClient(
                options=ClaudeAgentOptions(can_use_tool=planning_permissions.can_use_tool)
            ),
            ClientCallbacks(),
        )
        server = PolicyServer(socket_path, factory.authorize)
        await server.start()
        try:
            result = await invoke_hook(socket_path, server.token, tool=tool, arguments=arguments)
            if allowed:
                assert result == {}
            else:
                assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        finally:
            await server.close()
