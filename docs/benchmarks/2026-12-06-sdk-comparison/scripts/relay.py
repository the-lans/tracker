import json
import os
import time
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

ROOT = Path("/research/results")


async def relay(request: Request):
    if request.url.path == "/mcp":
        if request.headers.get("authorization") != "Bearer research-mcp":
            return JSONResponse({"error": "mcp test auth required"}, status_code=401)
        if request.method != "POST":
            return JSONResponse({}, status_code=405)
        data = await request.json()
        method = data.get("method")
        with (ROOT / "mcp-requests.jsonl").open("a") as log:
            log.write(
                json.dumps(
                    {
                        "method": method,
                        "isolation": request.headers.get("x-tracker-isolation-path"),
                        "params": data.get("params"),
                    }
                )
                + "\n"
            )
        if "id" not in data:
            return JSONResponse({}, status_code=202)
        if method == "initialize":
            result = {
                "protocolVersion": data["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tracker-research-mcp", "version": "1.0"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "add",
                        "description": "Add two integer numbers for Tracker SDK research.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "a": {"type": "integer"},
                                "b": {"type": "integer"},
                            },
                            "required": ["a", "b"],
                            "additionalProperties": False,
                        },
                    }
                ]
            }
        elif method == "tools/call":
            args = data["params"]["arguments"]
            result = {
                "content": [{"type": "text", "text": str(args["a"] + args["b"])}],
                "isError": False,
            }
        else:
            result = {}
        return JSONResponse({"jsonrpc": "2.0", "id": data["id"], "result": result})
    if (
        request.headers.get("authorization") != "Bearer " + os.environ["RESEARCH_TOKEN"]
        and request.headers.get("x-api-key") != os.environ["RESEARCH_TOKEN"]
    ):
        return JSONResponse({"error": "research token required"}, status_code=401)
    if request.url.path == "/v1/models":
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {
                        "id": os.environ["MODEL"],
                        "object": "model",
                        "owned_by": "research",
                    }
                ],
            }
        )
    if request.url.path.startswith("/fail"):
        status = 429 if request.url.path.startswith("/fail429") else 401
        return JSONResponse(
            {
                "error": {
                    "message": "Synthetic research error",
                    "type": "rate_limit_exceeded"
                    if status == 429
                    else "invalid_api_key",
                    "code": "rate_limit_exceeded"
                    if status == 429
                    else "invalid_api_key",
                }
            },
            status_code=status,
        )
    if request.url.path not in (
        "/v1/responses",
        "/v1/messages",
        "/v1/messages/count_tokens",
    ):
        return JSONResponse({"error": "research route not allowed"}, status_code=404)
    data = await request.json()
    original_model = data.get("model")
    data["model"] = os.environ["MODEL_PREFIX"] + "/" + os.environ["MODEL"]
    if request.url.path == "/v1/responses":
        data.setdefault("reasoning", {})["effort"] = "low"
    else:
        data.setdefault("output_config", {})["effort"] = "low"
    with (ROOT / "relay-requests.jsonl").open("a") as log:
        log.write(
            json.dumps(
                {
                    "at": time.time(),
                    "path": request.url.path,
                    "original_model": original_model,
                    "keys": list(data),
                    "tools": [
                        x.get("name", x.get("type")) for x in data.get("tools", [])
                    ],
                    "input_types": [
                        x.get("type")
                        for x in data.get("input", [])
                        if isinstance(x, dict)
                    ],
                }
            )
            + "\n"
        )
    client = httpx.AsyncClient(timeout=180)
    headers = {
        "authorization": "Bearer " + os.environ["CLIPROXY_API_KEY"],
        "accept-encoding": "identity",
        "content-type": "application/json",
    }
    if request.url.path.startswith("/v1/messages"):
        headers["anthropic-version"] = "2023-06-01"
        if request.headers.get("anthropic-beta"):
            headers["anthropic-beta"] = request.headers["anthropic-beta"]
    upstream = await client.send(
        client.build_request(
            "POST",
            "http://cliproxy:8317" + request.url.path,
            json=data,
            headers=headers,
        ),
        stream=True,
    )
    with (ROOT / "relay-status.jsonl").open("a") as log:
        log.write(
            json.dumps(
                {
                    "at": time.time(),
                    "path": request.url.path,
                    "status": upstream.status_code,
                }
            )
            + "\n"
        )

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        stream(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "text/event-stream"),
    )


app = Starlette(routes=[Route("/{path:path}", relay, methods=["GET", "POST"])])
