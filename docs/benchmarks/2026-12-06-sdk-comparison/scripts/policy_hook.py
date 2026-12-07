import json
import sys
from pathlib import Path

data = json.load(sys.stdin)
mode = Path("/research/hook-mode").read_text().strip()
with Path("/research/results/hook-calls.jsonl").open("a") as log:
    log.write(json.dumps({"mode": mode, "event": data}) + "\n")
if mode == "crash":
    sys.exit(3)
if mode == "deny":
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "Research policy denied operation",
                }
            }
        )
    )
else:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            }
        )
    )
