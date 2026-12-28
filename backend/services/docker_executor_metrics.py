"""Fixed host measurements through the executor; no host filesystem in test containers."""

from __future__ import annotations

import os
from typing import Any

import httpx


async def measure(endpoint: str, *, ids: list[str] | None = None) -> dict[str, Any]:
    host = os.environ.get("DOCKER_HOST", "")
    if not host.startswith("unix://"):
        raise RuntimeError("Docker executor requires a Unix socket")
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=host.removeprefix("unix://")),
        base_url="http://executor",
        timeout=30,
    ) as client:
        if ids is None:
            response = await client.get("/tracker/" + endpoint)
        else:
            response = await client.post("/tracker/" + endpoint, json={"ids": ids})
        response.raise_for_status()
        return dict(response.json())
