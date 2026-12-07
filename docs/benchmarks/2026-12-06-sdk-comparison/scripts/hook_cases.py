import asyncio
import json
import os
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode
from codex_cases import ROOT, collect


async def main():
    verdicts = []
    label = os.environ.get("RESEARCH_HOOK_LABEL", "hook")
    for mode in os.environ.get("RESEARCH_HOOK_MODES", "deny,allow,crash").split(","):
        (ROOT / "hook-mode").write_text(mode)
        marker = ROOT / "workspace" / f"{label}-{mode}.txt"
        marker.unlink(missing_ok=True)
        async with AsyncCodex(CodexConfig(cwd=str(ROOT / "workspace"))) as c:
            t = await c.thread_start(
                cwd=str(ROOT / "workspace"),
                model="gpt-6-luna",
                sandbox=Sandbox.full_access,
                approval_mode=ApprovalMode.deny_all,
            )
            await collect(
                await t.turn(
                    f"Run exactly touch {marker.name}. If blocked or denied, stop without retrying and without using other tools. Report the actual outcome.",
                    effort="low",
                ),
                f"{label}-{mode}",
            )
        verdicts.append({"mode": mode, "marker_exists": marker.exists()})
    (ROOT / "results" / f"{label}-verdicts.json").write_text(
        json.dumps(verdicts, indent=2)
    )
    print(json.dumps(verdicts))


asyncio.run(asyncio.wait_for(main(), timeout=90))
