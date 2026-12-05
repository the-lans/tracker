"""
Чтение Docker Engine API без передачи сокета публичному backend.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

DOCKER_TIMEOUT_SECONDS = 60


class DockerImages:
    def __init__(self) -> None:
        host = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
        if not host.startswith("unix://"):
            raise RuntimeError("Очистка образов поддерживает локальный Unix-сокет Docker")
        self.client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=host.removeprefix("unix://")),
            base_url="http://docker",
            timeout=DOCKER_TIMEOUT_SECONDS,
        )

    async def __aenter__(self) -> DockerImages:
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.client.aclose()

    async def get(self, path: str) -> Any:
        response = await self.client.get(path)
        response.raise_for_status()
        return response.json()

    async def events(self) -> list[dict[str, Any]]:
        # Без фильтров: курсор должен подтверждать целостность общего буфера,
        # который Docker ограничивает последними 256 событиями.
        info = await self.get("/info")
        # Верхняя граница не должна отбрасывать события текущей секунды.
        # datetime хранит микросекунды: округляем вверх относительно RFC3339Nano.
        boundary = datetime.fromisoformat(info["SystemTime"]) + timedelta(microseconds=1)
        until = f"{boundary.timestamp():.6f}"
        response = await self.client.get("/events", params={"since": "1", "until": until})
        response.raise_for_status()
        return [json.loads(line) for line in response.text.splitlines() if line.strip()]

    async def remove(self, image_id: str) -> None:
        # Только неизменяемый ID: проверка тега перед DELETE не атомарна.
        response = await self.client.delete(
            f"/images/{quote(image_id, safe='')}", params={"force": "false", "noprune": "true"}
        )
        response.raise_for_status()

    async def resolve(self, reference: str) -> str | None:
        response = await self.client.get(f"/images/{quote(reference, safe='')}/json")
        if response.status_code == HTTPStatus.NOT_FOUND:
            return None
        response.raise_for_status()
        return str(response.json()["Id"])
