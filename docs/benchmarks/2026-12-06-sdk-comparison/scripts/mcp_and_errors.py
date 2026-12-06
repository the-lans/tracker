import asyncio
import json
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode
from codex_cases import collect, ROOT, RESULTS


async def main():
    overrides = (
        'mcp_servers.research.url="http://tracker-sdk-relay:8320/mcp"',
        'mcp_servers.research.http_headers={Authorization="Bearer research-mcp", "X-Tracker-Isolation-Path"="/research/workspace"}',
    )
    async with AsyncCodex(
        CodexConfig(cwd=str(ROOT / "workspace"), config_overrides=overrides)
    ) as c:
        t = await c.thread_start(
            model="gpt-6-luna",
            cwd=str(ROOT / "workspace"),
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )
        await collect(
            await t.turn(
                "Call the MCP research add tool with a=19 and b=23. Do not compute yourself or use a shell. Reply MCP_RESULT=<tool result>.",
                effort="low",
            ),
            "codex-mcp",
        )
    for status in (401, 429):
        overrides = (
            f'model_providers.tracker_research.base_url="http://tracker-sdk-relay:8320/fail{status}/v1"',
        )
        async with AsyncCodex(
            CodexConfig(cwd=str(ROOT / "workspace"), config_overrides=overrides)
        ) as c:
            t = await c.thread_start(
                model="gpt-6-luna",
                cwd=str(ROOT / "workspace"),
                sandbox=Sandbox.read_only,
                approval_mode=ApprovalMode.deny_all,
            )
            await collect(
                await t.turn("Reply OK.", effort="low"), f"codex-error-{status}"
            )
    (ROOT / "results" / "mcp-errors-summary.json").write_text(
        json.dumps(RESULTS, indent=2)
    )


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=120))
