"""
Доверенные измерения хоста через executor без доступа тестовых контейнеров к его файлам.
"""

from __future__ import annotations

import os
from http import HTTPStatus
from typing import Any

import httpx

MEASUREMENT_TIMEOUT_SECONDS = 30


class MeasurementError(RuntimeError):
    """
    Безопасная диагностика транспорта и HTTP-статуса для повторного допуска.
    """

    def __init__(self, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        reasons: dict[int | None, str] = {
            HTTPStatus.FORBIDDEN: "доступ к измерению запрещён",
            HTTPStatus.CONFLICT: "контейнер изменился во время измерения",
        }
        reason = reasons.get(status_code, "сервис измерений недоступен")
        suffix = f" (HTTP {status_code})" if status_code is not None else " (транспорт)"
        super().__init__(f"Docker executor: {reason}{suffix}")


async def measure(endpoint: str, *, ids: list[str] | None = None) -> dict[str, Any]:
    host = os.environ.get("DOCKER_HOST", "")
    if not host.startswith("unix://"):
        raise RuntimeError("Docker executor requires a Unix socket")
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=host.removeprefix("unix://")),
            base_url="http://executor",
            timeout=MEASUREMENT_TIMEOUT_SECONDS,
        ) as client:
            if ids is None:
                response = await client.get("/tracker/" + endpoint)
            else:
                response = await client.post("/tracker/" + endpoint, json={"ids": ids})
            response.raise_for_status()
            return dict(response.json())
    except httpx.HTTPStatusError as exc:
        raise MeasurementError(status_code=exc.response.status_code) from exc
    except httpx.HTTPError as exc:
        raise MeasurementError() from exc
