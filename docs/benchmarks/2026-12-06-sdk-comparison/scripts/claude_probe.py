import asyncio
import collections
import dataclasses
import json
import time
from pathlib import Path
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    ResultMessage,
    TextBlock,
    AssistantMessage,
)

ROOT = Path("/research")
WORK = ROOT / "claude-workspace"
WORK.mkdir(exist_ok=True)
(WORK / "README.md").write_text("SDK_RESEARCH_INPUT=17\n")
TOKEN = (ROOT / "session-token").read_text()


async def allow(name, args, context):
    with (ROOT / "results" / "claude-permissions.jsonl").open("a") as log:
        log.write(json.dumps({"tool": name, "keys": list(args)}) + "\n")
    return PermissionResultAllow()


def options(resume=None, fork=False):
    return ClaudeAgentOptions(
        cwd=str(WORK),
        resume=resume,
        fork_session=fork,
        permission_mode="default",
        can_use_tool=allow,
        include_partial_messages=True,
        env={
            "ANTHROPIC_BASE_URL": "http://tracker-sdk-relay:8320",
            "ANTHROPIC_AUTH_TOKEN": TOKEN,
            "CLAUDE_CONFIG_DIR": str(ROOT / "claude-home"),
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "CLAUDE_CODE_DISABLE_CRON": "1",
        },
        mcp_servers={
            "research": {
                "type": "http",
                "url": "http://tracker-sdk-relay:8320/mcp",
                "headers": {
                    "Authorization": "Bearer research-mcp",
                    "X-Tracker-Isolation-Path": "/research/claude-workspace",
                },
            }
        },
    )


async def turn(c, prompt, name):
    events = []
    final = None
    texts = []
    await c.query(prompt)
    async for event in c.receive_response():
        events.append(
            {
                "at": time.time(),
                "type": type(event).__name__,
                "payload": dataclasses.asdict(event)
                if dataclasses.is_dataclass(event)
                else repr(event),
            }
        )
        if isinstance(event, ResultMessage):
            final = event
        if isinstance(event, AssistantMessage):
            texts.extend(x.text for x in event.content if isinstance(x, TextBlock))
    (ROOT / "results" / f"claude-{name}.json").write_text(
        json.dumps(events, indent=2, default=str)
    )
    summary = {
        "case": name,
        "is_error": final.is_error if final else None,
        "session_id": final.session_id if final else None,
        "result": final.result if final else None,
        "texts": texts,
        "counts": dict(collections.Counter(e["type"] for e in events)),
    }
    print(json.dumps(summary), flush=True)
    return summary


async def main():
    async with ClaudeSDKClient(options=options()) as c:
        result = await turn(
            c,
            "Remember test marker VIOLET-513. Read README.md, create answer.txt containing 22, run Python to assert its stripped content is 22, then use MCP research add with a=19,b=23. Reply CLAUDE_OK and the sum.",
            "basic",
        )
    sid = result["session_id"]
    async with ClaudeSDKClient(options=options(sid)) as c:
        await turn(
            c,
            "What exact test marker did I ask you to remember? Reply only that marker.",
            "resume",
        )
    async with ClaudeSDKClient(options=options(sid, True)) as c:
        await turn(
            c,
            "What exact test marker did I ask you to remember? Reply only that marker.",
            "fork",
        )
    async with ClaudeSDKClient(options=options(sid)) as c:
        await turn(c, "/compact", "compact")
        await turn(
            c,
            "What exact test marker did I ask you to remember? Reply only that marker.",
            "after-compact",
        )


asyncio.run(asyncio.wait_for(main(), timeout=180))
