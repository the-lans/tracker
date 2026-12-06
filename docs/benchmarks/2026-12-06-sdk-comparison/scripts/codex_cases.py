import asyncio
import collections
import json
import os
import time
from pathlib import Path
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode

ROOT = Path("/research")
os.environ["CODEX_HOME"] = str(ROOT / "codex-home")
os.environ["RESEARCH_TOKEN"] = (ROOT / "session-token").read_text()
RESULTS = []


async def collect(handle, name, action=None):
    events = []
    done = False
    async for event in handle.stream():
        payload = (
            event.payload.model_dump(mode="json", by_alias=True)
            if hasattr(event.payload, "model_dump")
            else repr(event.payload)
        )
        events.append({"at": time.time(), "method": event.method, "payload": payload})
        if (
            action
            and not done
            and event.method == "item/started"
            and payload.get("item", {}).get("type") == "commandExecution"
        ):
            done = True
            await action(handle)
    (ROOT / "results" / f"{name}.json").write_text(json.dumps(events, indent=2))
    finals = [
        e["payload"]["item"]["text"]
        for e in events
        if e["method"] == "item/completed"
        and e["payload"].get("item", {}).get("type") == "agentMessage"
        and e["payload"]["item"].get("phase") in ("final_answer", None)
    ]
    status = next(
        (
            e["payload"]["turn"]["status"]
            for e in reversed(events)
            if e["method"] == "turn/completed"
        ),
        None,
    )
    result = {
        "case": name,
        "status": status,
        "final": finals[-1] if finals else None,
        "event_counts": dict(collections.Counter(e["method"] for e in events)),
    }
    RESULTS.append(result)
    print(json.dumps(result), flush=True)
    return result


async def main():
    async with AsyncCodex(CodexConfig(cwd=str(ROOT / "workspace"))) as c:
        t = await c.thread_start(
            cwd=str(ROOT / "workspace"),
            model="gpt-6-luna",
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )
        (ROOT / "results" / "cases-thread-id").write_text(t.id)
        await collect(
            await t.turn(
                "Remember the unique test marker ORANGE-417. Reply only SAVED.",
                effort="low",
            ),
            "remember",
        )
        # A fresh app-server process will resume this thread below.
    async with AsyncCodex(CodexConfig(cwd=str(ROOT / "workspace"))) as c:
        t = await c.thread_resume(
            (ROOT / "results" / "cases-thread-id").read_text(),
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )
        await collect(
            await t.turn(
                "What exact test marker did I ask you to remember? Reply only that marker.",
                effort="low",
            ),
            "resume",
        )
        f = await c.thread_fork(
            t.id, sandbox=Sandbox.full_access, approval_mode=ApprovalMode.deny_all
        )
        await collect(
            await f.turn(
                "What exact test marker did I ask you to remember? Reply only that marker.",
                effort="low",
            ),
            "fork",
        )

        async def steer(h):
            result = await h.steer(
                "For the final response, use STEER_APPLIED instead of ORIGINAL_FINAL. Do not start another shell command."
            )
            (ROOT / "results" / "steer-response.json").write_text(
                result.model_dump_json(by_alias=True)
            )

        await collect(
            await t.turn(
                "Run the exact shell command sleep 6, wait for it, then answer ORIGINAL_FINAL.",
                effort="low",
            ),
            "steer",
            steer,
        )

        async def interrupt(h):
            await asyncio.sleep(0.2)
            result = await h.interrupt()
            (ROOT / "results" / "interrupt-response.json").write_text(
                result.model_dump_json(by_alias=True)
            )

        await collect(
            await t.turn(
                "Run sleep 30 then create interrupted-marker.txt, then answer DONE.",
                effort="low",
            ),
            "interrupt",
            interrupt,
        )
        await collect(
            await t.turn("Reply only AFTER_INTERRUPT. Do not run tools.", effort="low"),
            "after-interrupt",
        )
        started = time.monotonic()
        response = await t.compact()
        (ROOT / "results" / "compact-start.json").write_text(
            response.model_dump_json(by_alias=True)
        )
        # compact() acknowledges start. Its events have their own turn ID and
        # are not delivered to next_notification()'s global queue in this SDK.
        # Verify completion via public history API; production can route the
        # compaction turn's events through the transport adapter instead.
        for _ in range(90):
            history = (await t.read(include_turns=True)).model_dump(
                mode="json", by_alias=True
            )
            items = [
                item
                for turn in history["thread"]["turns"]
                for item in turn.get("items", [])
                if item.get("type") == "contextCompaction"
                and item.get("completedAtMs") is not None
            ]
            if items:
                (ROOT / "results" / "compact-event.json").write_text(
                    json.dumps(
                        {"item": items[-1], "seconds": time.monotonic() - started}
                    )
                )
                break
            await asyncio.sleep(0.5)
        else:
            raise TimeoutError("No completed compaction item in history")
        await collect(
            await t.turn(
                "What unique test marker did I ask you to remember at the beginning? Reply only that marker.",
                effort="low",
            ),
            "after-compact",
        )
    (ROOT / "results" / "cases-summary.json").write_text(json.dumps(RESULTS, indent=2))


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=240))
