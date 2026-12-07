"""Исследовательский прототип общего потока; не клиент production."""

import asyncio
import dataclasses
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol

from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode

ROOT = Path("/research")
os.environ["CODEX_HOME"] = str(ROOT / "codex-home")
os.environ["RESEARCH_TOKEN"] = (ROOT / "session-token").read_text()


@dataclasses.dataclass
class Event:
    kind: str
    text: str | None = None
    call_id: str | None = None
    tool: str | None = None
    status: str | None = None


class AgentClient(Protocol):
    async def open(self) -> None: ...
    def run(self, prompt: str) -> AsyncIterator[Event]: ...
    async def close(self) -> None: ...


class CodexAdapter:
    async def open(self):
        self.client = AsyncCodex(CodexConfig(cwd=str(ROOT / "workspace")))
        await self.client.__aenter__()
        self.thread = await self.client.thread_start(
            cwd=str(ROOT / "workspace"),
            model="gpt-6-luna",
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )

    async def run(self, prompt):
        turn = await self.thread.turn(prompt, effort="low")
        async for message in turn.stream():
            p = message.payload.model_dump(mode="json", by_alias=True)
            if message.method == "item/agentMessage/delta":
                yield Event("text_delta", text=p["delta"])
            if message.method in ("item/started", "item/completed"):
                item = p.get("item", {})
                if item.get("type") in (
                    "commandExecution",
                    "fileChange",
                    "mcpToolCall",
                    "dynamicToolCall",
                ):
                    yield Event(
                        "tool_started"
                        if message.method == "item/started"
                        else "tool_finished",
                        call_id=item["id"],
                        tool=item["type"],
                        status=item.get("status"),
                    )
                if (
                    message.method == "item/completed"
                    and item.get("type") == "agentMessage"
                    and item.get("phase") in ("final_answer", None)
                ):
                    yield Event("final", text=item["text"])
            if message.method == "turn/completed":
                yield Event("turn_finished", status=p["turn"]["status"])

    async def close(self):
        await self.client.close()


async def main():
    # Claude is installed in the base environment, added only for this probe.
    from claude_agent_sdk import (
        ClaudeAgentOptions,
        ClaudeSDKClient,
        AssistantMessage,
        UserMessage,
        ResultMessage,
        StreamEvent,
        ToolUseBlock,
        ToolResultBlock,
        PermissionResultAllow,
    )

    class ClaudeAdapter:
        async def open(self):
            async def allow(*args):
                return PermissionResultAllow()

            self.client = ClaudeSDKClient(
                options=ClaudeAgentOptions(
                    cwd=str(ROOT / "workspace"),
                    permission_mode="default",
                    can_use_tool=allow,
                    include_partial_messages=True,
                    env={
                        "ANTHROPIC_BASE_URL": "http://tracker-sdk-relay:8320",
                        "ANTHROPIC_AUTH_TOKEN": os.environ["RESEARCH_TOKEN"],
                        "CLAUDE_CONFIG_DIR": str(ROOT / "common-claude-home"),
                        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
                        "CLAUDE_CODE_DISABLE_CRON": "1",
                    },
                )
            )
            await self.client.connect()

        async def run(self, prompt):
            await self.client.query(prompt)
            async for message in self.client.receive_response():
                if isinstance(message, StreamEvent):
                    delta = message.event.get("delta", {})
                    if delta.get("type") == "text_delta":
                        yield Event("text_delta", text=delta["text"])
                if isinstance(message, AssistantMessage):
                    for block in message.content:
                        if isinstance(block, ToolUseBlock):
                            yield Event(
                                "tool_started", call_id=block.id, tool=block.name
                            )
                if isinstance(message, UserMessage) and isinstance(
                    message.content, list
                ):
                    for block in message.content:
                        if isinstance(block, ToolResultBlock):
                            yield Event(
                                "tool_finished",
                                call_id=block.tool_use_id,
                                status="failed" if block.is_error else "completed",
                            )
                if isinstance(message, ResultMessage):
                    yield Event("final", text=message.result)
                    yield Event(
                        "turn_finished",
                        status="failed" if message.is_error else "completed",
                    )

        async def close(self):
            await self.client.disconnect()

    summary = []
    for name, client in [("codex", CodexAdapter()), ("claude", ClaudeAdapter())]:
        client: AgentClient
        events = []
        await client.open()
        try:
            async for event in client.run(
                'Run exactly python3 -c "assert 2+3 == 5; print(5)" with your command execution tool, then reply only COMMON_OK. Do not edit files.'
            ):
                events.append(dataclasses.asdict(event))
        finally:
            await client.close()
        assert any(e["kind"] == "tool_started" for e in events), name
        assert any(e["kind"] == "tool_finished" for e in events), name
        assert any(e["kind"] == "final" and e["text"] == "COMMON_OK" for e in events), (
            name
        )
        assert (
            events[-1]["kind"] == "turn_finished"
            and events[-1]["status"] == "completed"
        ), name
        (ROOT / "results" / f"common-{name}.json").write_text(
            json.dumps(events, indent=2)
        )
        summary.append({"runtime": name, "events": len(events), "checks": "passed"})
    (ROOT / "results" / "common-summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary))


asyncio.run(asyncio.wait_for(main(), timeout=120))
