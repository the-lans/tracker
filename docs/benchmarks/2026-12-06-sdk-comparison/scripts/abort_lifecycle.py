import asyncio
import json
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode
from codex_cases import ROOT, collect


async def main():
    marker = ROOT / "workspace" / "abort-container-marker.txt"
    marker.unlink(missing_ok=True)
    async with AsyncCodex(CodexConfig(cwd=str(ROOT / "workspace"))) as c:
        t = await c.thread_start(
            cwd=str(ROOT / "workspace"),
            model="gpt-6-luna",
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )

        async def cancel(h):
            await h.interrupt()

        result = await collect(
            await t.turn(
                "Run exactly sleep 15 && touch abort-container-marker.txt, then reply DONE.",
                effort="low",
            ),
            "abort-container",
            cancel,
        )
        (ROOT / "results" / "abort-container-ready.json").write_text(
            json.dumps({"thread_id": t.id, "status": result["status"]})
        )
        await asyncio.sleep(40)


asyncio.run(main())
