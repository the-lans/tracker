"""Проверяет сохранённые результаты экспериментов, без новых запросов к модели."""

import json
from pathlib import Path

ROOT = Path("/research/results")
WORK = Path("/research/workspace")
checks = []


def load(name):
    return json.loads((ROOT / name).read_text())


def check(name, condition):
    assert condition, name
    checks.append({"name": name, "status": "passed"})


for runtime in ("claude", "codex"):
    es = load(f"common-{runtime}.json")
    kinds = {e["kind"] for e in es}
    check(
        "common-" + runtime,
        {"tool_started", "tool_finished", "final", "turn_finished"} <= kinds
        and es[-1]["status"] == "completed",
    )
check(
    "python-basic",
    load("python-basic-result.json")["final"] == "PROBE_OK"
    and (WORK / "answer.txt").read_text().strip() == "22",
)
es = [
    json.loads(line)["event"]
    for line in (ROOT / "typescript-basic.jsonl").read_text().splitlines()
]
check(
    "typescript-basic",
    es[-1]["type"] == "turn.completed"
    and any(e.get("item", {}).get("text") == "TS_OK" for e in es),
)
for name, text in [
    ("remember", "SAVED"),
    ("resume", "ORANGE-417"),
    ("fork", "ORANGE-417"),
    ("steer", "STEER_APPLIED"),
    ("after-interrupt", "AFTER_INTERRUPT"),
    ("after-compact", "ORANGE-417"),
    ("codex-mcp", "MCP_RESULT=42"),
]:
    es = load(name + ".json")
    check(
        name,
        any(
            e["method"] == "item/completed"
            and e["payload"].get("item", {}).get("text") == text
            for e in es
        )
        and es[-1]["payload"]["turn"]["status"] == "completed",
    )
check(
    "interrupt",
    load("interrupt.json")[-1]["payload"]["turn"]["status"] == "interrupted",
)
check(
    "interrupt-does-not-guarantee-process-stop",
    load("interrupt-isolated-verdict.json")["marker_exists_after_wait"] is True,
)
check(
    "abort-container-stops-process",
    load("abort-container-verdict.json")["marker_exists"] is False,
)
check(
    "compaction-completed",
    load("compact-event.json")["item"]["completedAtMs"] is not None,
)


def claude_result(name):
    return next(
        e["payload"]
        for e in load("claude-" + name + ".json")
        if e["type"] == "ResultMessage"
    )


for name, text in [
    ("resume", "VIOLET-513"),
    ("fork", "VIOLET-513"),
    ("after-compact", "VIOLET-513"),
    ("mcp-eager", "MCP_RESULT=42"),
]:
    result = claude_result(name)
    check("claude-" + name, not result["is_error"] and result["result"] == text)
check("claude-compact", not claude_result("compact")["is_error"])
check(
    "claude-fork-new-id",
    claude_result("fork")["session_id"] != claude_result("resume")["session_id"],
)
check(
    "dynamic-tool",
    any(
        i.get("text") == "TRACKER_CALLBACK_42"
        for i in load("lowlevel-dynamic-tool.json")["turn"]["items"]
    ),
)
check(
    "denied-action",
    not (WORK / "denied-marker.txt").exists()
    and load("lowlevel-denied.json")["turn"]["status"] == "completed",
)
check("approved-action", (WORK / "approved-marker.txt").read_text() == "approved")
check(
    "plan-question",
    any(
        "Research option B" in i.get("text", "")
        for i in load("lowlevel-plan-question.json")["turn"]["items"]
    ),
)
for status in (401, 429):
    es = load(f"codex-error-{status}.json")
    check(
        f"synthetic-http-{status}",
        es[-1]["payload"]["turn"]["status"] == "failed"
        and str(status) in str(es[-1]["payload"]["turn"]["error"]),
    )
check(
    "cross-runtime-rejected",
    "no rollout found" in load("cross-runtime-resume.json")["message"],
)
check(
    "gateway-responses-rejected",
    load("current-gateway-responses.json")["status"] == 404,
)
check(
    "default-sandbox-incompatible",
    load("sandbox-comparison.json")[0]["response"]["exitCode"] != 0,
)
check(
    "legacy-landlock-incompatible",
    load("sandbox-comparison.json")[1]["response"]["exitCode"] != 0,
)
check(
    "sandbox-nonroot-unconfined",
    load("sandbox-nonroot-unconfined.json")[0]["response"]["exitCode"] == 0
    and "OUTSIDE_WRITE_DENIED"
    in load("sandbox-nonroot-unconfined.json")[0]["response"]["stdout"],
)
check(
    "sandbox-control",
    load("sandbox-control.json")["outside_write_without_codex_sandbox"] == "allowed",
)
for result in load("hook-verdicts.json"):
    check(
        "hook-" + result["mode"], result["marker_exists"] is (result["mode"] != "deny")
    )
check(
    "hook-fail-closed", load("hook-closed-verdicts.json")[0]["marker_exists"] is False
)
check(
    "structured-plan-result",
    json.loads(load("structured-output.json")["final"])
    == {
        "protocol": "tracker-plan-result-v1",
        "status": "completed",
        "summary": "SCHEMA_OK",
    },
)
(ROOT / "verification.json").write_text(json.dumps(checks, indent=2))
print(f"{len(checks)} research assertions passed")
