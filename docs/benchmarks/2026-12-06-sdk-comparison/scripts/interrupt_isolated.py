import asyncio
import json
import uuid
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode
from codex_cases import ROOT, collect


async def main():
    marker = ROOT / "workspace" / f"interrupt-{uuid.uuid4().hex}.txt"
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
                f"Run exactly sleep 5 && touch {marker.name}, then reply DONE.",
                effort="low",
            ),
            "interrupt-isolated",
            cancel,
        )
        await collect(
            await t.turn(
                "Reply only AFTER_CANCEL. Do not execute commands or finish the previous request.",
                effort="low",
            ),
            "after-cancel-isolated",
        )
        await asyncio.sleep(6)
        outcome = {
            "status": result["status"],
            "marker_path": str(marker),
            "marker_exists_after_wait": marker.exists(),
        }
        (ROOT / "results" / "interrupt-isolated-verdict.json").write_text(
            json.dumps(outcome, indent=2)
        )
        print(json.dumps(outcome))


asyncio.run(asyncio.wait_for(main(), timeout=60))
