import asyncio
import json
import os
import time
from pathlib import Path

os.environ["CODEX_HOME"] = "/research/codex-home"
os.environ["RESEARCH_TOKEN"] = Path("/research/session-token").read_text()
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode


async def main():
    out = Path("/research/results/python-basic.jsonl").open("w")
    async with AsyncCodex(CodexConfig(cwd="/research/workspace")) as client:
        thread = await client.thread_start(
            cwd="/research/workspace",
            model="gpt-6-luna",
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )
        turn = await thread.turn(
            "Read README.md using a tool. Create answer.txt with the numeric value plus 5, run a Python assert that checks answer.txt contains 22, then answer PROBE_OK. Use only this workspace.",
            effort="low",
        )
        final = None
        status = None
        async for event in turn.stream():
            data = {
                "method": event.method,
                "payload": event.payload.model_dump(mode="json", by_alias=True)
                if hasattr(event.payload, "model_dump")
                else repr(event.payload),
            }
            out.write(
                json.dumps({"at": time.time(), "event": data}, default=str) + "\n"
            )
            out.flush()
            if event.method == "item/completed":
                item = data["payload"].get("item", {})
                if item.get("type") == "agentMessage":
                    final = item.get("text")
            if event.method == "turn/completed":
                status = data["payload"]["turn"]["status"]
        print("RESULT", status, final)
        Path("/research/results/python-thread-id").write_text(thread.id)
        Path("/research/results/python-basic-result.json").write_text(
            json.dumps({"status": str(status), "final": final})
        )


asyncio.run(main())
