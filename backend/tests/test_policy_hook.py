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

from clients.agent_permissions import PolicyServer, ToolDecision

HOOK = Path(__file__).resolve().parents[2] / "runners/tracker-session/policy_hook.py"


@pytest.fixture
def socket_path() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="t127-hook-") as directory:
        yield Path(directory) / "policy.sock"


async def invoke_hook(path: Path, token: str) -> dict[str, Any]:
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
            json.dumps({"tool_name": "Bash", "tool_input": {"command": "pwd"}}).encode()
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
