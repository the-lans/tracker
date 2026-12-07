"""
Обязательная проверка Codex tools через Unix socket доверенного воркера.
"""

from __future__ import annotations

import json
import os
import socket
import sys

MAX_BYTES = 256 * 1024
POLICY_TIMEOUT_SECONDS = 610
DENIED_MESSAGE = "Проверка разрешения Tracker недоступна"


def main() -> None:
    decision = {"allow": False, "message": DENIED_MESSAGE}
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Превышен размер запроса")
        event = json.loads(raw)
        tool_input = event["tool_input"]
        if event["tool_name"] == "apply_patch" and isinstance(tool_input, str):
            tool_input = {"command": tool_input}
        request = {
            "token": os.environ["TRACKER_POLICY_TOKEN"],
            "tool": event["tool_name"],
            "input": tool_input,
        }
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(POLICY_TIMEOUT_SECONDS)
            connection.connect(os.environ["TRACKER_POLICY_SOCKET"])
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as stream:
                response = stream.readline(MAX_BYTES + 1)
            if len(response) > MAX_BYTES:
                raise ValueError("Превышен размер ответа")
            decision = json.loads(response)
    except (KeyError, OSError, TypeError, ValueError):
        # Аргументы исключения могут содержать секреты задачи.
        decision = {"allow": False, "message": DENIED_MESSAGE}
    if decision.get("allow") is True:
        # Codex принимает разрешение как успешный пустой ответ hook.
        # permissionDecision=allow относится к Claude и блокирует этот протокол.
        output = {}
    else:
        output = {
            "permissionDecision": "deny",
            "permissionDecisionReason": decision.get("message", "Действие запрещено"),
        }
    if decision.get("allow") is True and isinstance(decision.get("updated_input"), dict):
        output["updatedInput"] = decision["updated_input"]
    payload = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **output}} if output else {}
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
