import asyncio
import contextvars
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, "/backend")
from clients.codex_agent import CodexRuntime, CodexRuntimeConfig
from clients.agent_permissions import ToolDecision
from clients.host_tools import HostTool

owner = contextvars.ContextVar("owner", default="missing")
state = {}


class Api(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))
        state["requests"] += 1

        first = state["requests"] == 1
        if first:
            if state["kind"] == "host":
                item = {
                    "type": "function_call",
                    "id": "fc_probe",
                    "call_id": "call_probe",
                    "name": "probe",
                    "arguments": "{}",
                }
            elif state["kind"] == "patch":
                patch = "apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: marker\n+created\n*** End Patch\nPATCH"
                item = {
                    "type": "function_call",
                    "id": "patch_1",
                    "call_id": "call_patch",
                    "name": "exec_command",
                    "arguments": json.dumps({"cmd": patch, "max_output_chars": 2000}),
                }
            else:
                item = {
                    "type": "function_call",
                    "id": "fc_shell",
                    "call_id": "call_shell",
                    "name": "exec_command",
                    "arguments": json.dumps(
                        {
                            "cmd": "sleep 0.5"
                            if state["kind"] == "steer"
                            else "touch " + str(state["marker"]),
                            "max_output_chars": 2000,
                        }
                    ),
                }
        else:
            item = {
                "type": "message",
                "id": "msg_done",
                "role": "assistant",
                "phase": "final_answer",
                "status": "completed",
                "content": [{"type": "output_text", "text": "SMOKE_OK", "annotations": []}],
            }
        response = {
            "id": "resp_" + str(state["requests"]),
            "object": "response",
            "created_at": 1,
            "model": "test-model",
            "status": "completed",
            "output": [item],
            "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
        }
        events = [
            ("response.created", {"response": {**response, "status": "in_progress", "output": []}}),
            (
                "response.output_item.added",
                {
                    "output_index": 0,
                    "item": {**item, "arguments": ""}
                    if first and item["type"] == "function_call"
                    else item,
                },
            ),
        ]
        if first and item["type"] == "function_call":
            events += [
                (
                    "response.function_call_arguments.delta",
                    {"output_index": 0, "item_id": item["id"], "delta": item["arguments"]},
                ),
                (
                    "response.function_call_arguments.done",
                    {"output_index": 0, "item_id": item["id"], "arguments": item["arguments"]},
                ),
            ]
        events += [
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": response}),
        ]
        raw = b"".join(
            (
                "event: " + name + "\ndata: " + json.dumps({"type": name, **payload}) + "\n\n"
            ).encode()
            for name, payload in events
        )
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


async def case(api, kind, mode):
    root = Path("/tmp/t127") / (kind + "-" + mode)
    root.mkdir(parents=True, exist_ok=True)
    marker = root / "marker"
    state.clear()
    state.update(requests=0, kind=kind, marker=marker)
    seen = []

    async def authorize(name, args):
        seen.append((name, owner.get()))
        if mode == "crash":
            raise RuntimeError("synthetic policy failure")
        return ToolDecision(mode == "allow", "test policy")

    async def handler(args):
        assert owner.get() == "owned"
        marker.touch()
        return {"content": [{"type": "text", "text": "HOST_OK"}]}

    token = owner.set("owned")
    runtime = CodexRuntime(
        CodexRuntimeConfig(
            cwd=str(root),
            config_dir=root / "config",
            cli_path="/usr/local/bin/codex",
            env={
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_port}",
                "ANTHROPIC_AUTH_TOKEN": "synthetic-local-token",
            },
            authorize=authorize,
            host_tools={"probe": HostTool("probe", "Проверка контекста владельца", {}, handler)},
        )
    )
    try:
        async with asyncio.timeout(45):
            events = []
            async for event in runtime.events(
                "Выполни назначенный тестовый инструмент.",
                model="gpt-5.3-codex",
                effort="low",
                mode=None,
            ):
                events.append(event.kind)
                if event.kind == "turn/completed":
                    assert event.payload["turn"]["status"] == "completed", event.payload
        assert marker.exists() == (mode == "allow"), (
            kind,
            mode,
            "marker",
            marker.exists(),
            seen,
            events,
        )
        assert seen and all(value == "owned" for _, value in seen), (kind, mode, seen)
        assert "turn/completed" in events
        print(
            json.dumps(
                {
                    "kind": kind,
                    "policy": mode,
                    "marker": marker.exists(),
                    "callbacks": seen,
                    "requests": state["requests"],
                    "completed": True,
                }
            ),
            flush=True,
        )
    finally:
        await runtime.close()
        owner.reset(token)


async def steer_case(api):
    root = Path("/tmp/steer-check")
    root.mkdir()
    state.clear()
    state.update(requests=0, kind="steer", marker=root / "unused")

    async def authorize(name, args):
        return ToolDecision(True)

    runtime = CodexRuntime(
        CodexRuntimeConfig(
            cwd=str(root),
            config_dir=root / "config",
            cli_path="/usr/local/bin/codex",
            env={
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_port}",
                "ANTHROPIC_AUTH_TOKEN": "synthetic-local-token",
            },
            authorize=authorize,
        )
    )
    message_id = "probe-message"
    injected = False
    try:
        async with asyncio.timeout(30):
            async for event in runtime.events(
                "Выполни тест.", model="gpt-5.3-codex", effort="low", mode=None
            ):
                if (
                    event.kind == "item/started"
                    and event.payload.get("item", {}).get("type") == "commandExecution"
                    and not injected
                ):
                    await runtime.steer("Сохрани уточнение", message_id)
                    injected = True
        assert injected
        assert message_id in await runtime.received_messages()
        await runtime.close()
        assert message_id in await runtime.received_messages()
        print(
            json.dumps(
                {"steer": True, "history_after_completion": True, "history_after_restart": True}
            )
        )
    finally:
        await runtime.close()


async def main():
    api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    try:
        for kind, mode in [
            ("host", "allow"),
            ("host", "deny"),
            ("host", "crash"),
            ("shell", "allow"),
            ("shell", "deny"),
            ("shell", "crash"),
            ("patch", "allow"),
            ("patch", "deny"),
            ("patch", "crash"),
        ]:
            await case(api, kind, mode)
        await steer_case(api)
    finally:
        api.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
