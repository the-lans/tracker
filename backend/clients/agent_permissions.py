"""
Независимые запросы политики и адаптация к существующему callback Tracker.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_POLICY_BYTES = 256 * 1024
POLICY_TIMEOUT_SECONDS = 600


@dataclass(frozen=True)
class ToolDecision:
    allow: bool
    message: str = "Действие запрещено политикой Tracker"
    updated_input: dict[str, Any] | None = None
    requires_approval: bool = False


PermissionCallback = Callable[[str, dict[str, Any]], Awaitable[ToolDecision]]


class PolicyServer:
    """
    Unix socket в volume сессии: без порта и доступа к backend/Redis из CLI.
    """

    def __init__(self, path: Path, callback: PermissionCallback) -> None:
        self.path = path
        self.callback = callback
        self.token = secrets.token_urlsafe(32)
        self._server: asyncio.Server | None = None
        self._pending: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Имя уникально для экземпляра; чужой живой socket не удаляем.
        self._server = await asyncio.start_unix_server(
            self._handle, path=str(self.path), limit=MAX_POLICY_BYTES
        )
        os.chmod(self.path, 0o600)

    async def cancel_pending(self) -> None:
        pending = list(self._pending)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        await self.cancel_pending()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self.path.unlink(missing_ok=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        response: dict[str, Any] = {"allow": False}
        task = asyncio.current_task()
        assert task is not None
        self._pending.add(task)
        try:
            async with asyncio.timeout(POLICY_TIMEOUT_SECONDS):
                raw = await reader.readline()
                request = json.loads(raw)
                if not isinstance(request, dict) or not secrets.compare_digest(
                    str(request.get("token", "")), self.token
                ):
                    return
                name, args = request.get("tool"), request.get("input")
                if not isinstance(name, str) or not isinstance(args, dict):
                    return
                decision = await self.callback(name, args)
                response = {
                    "allow": decision.allow,
                    "message": decision.message,
                    "updated_input": decision.updated_input,
                }
        except (Exception, asyncio.CancelledError):
            # Не записываем исключение: оно может содержать arguments с секретами.
            response = {"allow": False, "message": "Проверка разрешения прервана"}
        finally:
            self._pending.discard(task)
            try:
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            writer.close()
            await writer.wait_closed()
