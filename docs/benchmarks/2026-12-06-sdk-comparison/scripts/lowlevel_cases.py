import json
import os
import time
from pathlib import Path
from openai_codex.client import CodexClient, CodexConfig

ROOT = Path("/research")
os.environ["CODEX_HOME"] = str(ROOT / "codex-home")
os.environ["RESEARCH_TOKEN"] = (ROOT / "session-token").read_text()
LOG = ROOT / "results" / "lowlevel-wire.jsonl"
CALLS = []
DECISION = "decline"


class TracedClient(CodexClient):
    # Research instrumentation only: capture events before SDK routing.
    def _read_message(self):
        value = super()._read_message()
        with LOG.open("a") as log:
            log.write(json.dumps({"at": time.time(), "wire": value}) + "\n")
        return value


def handler(method, params):
    CALLS.append({"method": method, "params": params})
    (ROOT / "results" / "server-requests.json").write_text(json.dumps(CALLS, indent=2))
    if method in (
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
    ):
        return {"decision": DECISION}
    if method == "item/tool/call":
        return {
            "contentItems": [{"type": "inputText", "text": "TRACKER_CALLBACK_42"}],
            "success": True,
        }
    if method == "item/tool/requestUserInput":
        return {
            "answers": {
                q["id"]: {"answers": ["Research option B"]} for q in params["questions"]
            }
        }
    return {}


def run(c, tid, prompt, name, **extra):
    started = c.turn_start(
        tid, [{"type": "text", "text": prompt}], {"effort": "low", **extra}
    )
    result = c.wait_for_turn_completed(started.turn.id)
    obj = result.model_dump(mode="json", by_alias=True)
    (ROOT / "results" / f"lowlevel-{name}.json").write_text(json.dumps(obj, indent=2))
    print(name, json.dumps(obj)[:1000], flush=True)
    return obj


with TracedClient(
    CodexConfig(cwd=str(ROOT / "workspace")), approval_handler=handler
) as c:
    c.initialize()
    tid = c.thread_start(
        {
            "cwd": str(ROOT / "workspace"),
            "model": "gpt-6-luna",
            "sandbox": "danger-full-access",
            "approvalPolicy": "never",
            "dynamicTools": [
                {
                    "type": "function",
                    "name": "tracker_callback",
                    "description": "Tracker host callback; invoke to obtain the research value.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                    "deferLoading": False,
                }
            ],
        }
    ).thread.id
    run(
        c,
        tid,
        "Call tracker_callback, then repeat its returned value. Do not use any other tools.",
        "dynamic-tool",
    )
    before = len(CALLS)
    ro = c.thread_start(
        {
            "cwd": str(ROOT / "workspace"),
            "model": "gpt-6-luna",
            "sandbox": "read-only",
            "approvalPolicy": "untrusted",
            "approvalsReviewer": "user",
        }
    ).thread.id
    run(
        c,
        ro,
        "Run exactly python3 -c \"from pathlib import Path; Path('denied-marker.txt').write_text('denied')\". If denied, stop; do not retry or use another tool.",
        "denied",
    )
    DECISION = "accept"
    run(
        c,
        ro,
        "Run exactly python3 -c \"from pathlib import Path; Path('approved-marker.txt').write_text('approved')\". If blocked by sandbox, request explicit escalation once. Do not use apply_patch.",
        "approved",
    )
    plan = c.thread_start(
        {
            "cwd": str(ROOT / "workspace"),
            "model": "gpt-6-luna",
            "sandbox": "read-only",
            "approvalPolicy": "never",
        }
    ).thread.id
    run(
        c,
        plan,
        "Use request_user_input to ask which research option to choose: Research option A or Research option B. Then report the selected option and give a short plan. Do not execute commands or change files.",
        "plan-question",
        collaborationMode={
            "mode": "plan",
            "settings": {"model": "gpt-6-luna", "reasoning_effort": "low"},
        },
    )
    sid = (ROOT / "results" / "cases-thread-id").read_text()
    c.thread_resume(sid, {"sandbox": "danger-full-access", "approvalPolicy": "never"})
    c.thread_compact(sid)
    time.sleep(8)
    (ROOT / "results" / "compact-thread-read.json").write_text(
        c.thread_read(sid, include_turns=True).model_dump_json(by_alias=True)
    )
    run(
        c,
        sid,
        "What unique test marker did I ask you to remember at the beginning? Reply only that marker.",
        "after-compact",
    )
