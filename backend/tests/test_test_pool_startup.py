"""
Постоянный тестовый пул готов до запуска потребителя и восстанавливается независимо от уборки.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from services import maintenance_tasks, test_admission
from services import test_service_pool as pool
from tasks import periodic, test_pool_startup


class TestPoolStartup:
    async def test_complete_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ensure = AsyncMock()
        monkeypatch.setattr(pool, "ensure_services", ensure)
        docker = AsyncMock()
        await pool.ensure_persistent_services(docker)
        ensure.assert_awaited_once_with(
            docker, ["postgres", "mysql", "redis-0", "redis-1", "redis-2"]
        )

    async def test_blocks_on_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ensure = AsyncMock(side_effect=RuntimeError("сервис не готов"))
        monkeypatch.setattr(test_pool_startup, "ensure_persistent_services", ensure)
        with pytest.raises(RuntimeError, match="не готов"):
            await test_pool_startup.prepare()

    async def test_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def stalled(*args: object) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(pool, "ensure_services", stalled)
        monkeypatch.setattr(pool, "POOL_READY_TIMEOUT_SECONDS", 0.01)
        with pytest.raises(TimeoutError):
            await pool.ensure_persistent_services(AsyncMock())

    @pytest.mark.parametrize("failed", [False, True])
    async def test_maintenance_continues(
        self, monkeypatch: pytest.MonkeyPatch, failed: bool
    ) -> None:
        bodies: list[Callable[[AsyncSession], Awaitable[None]]] = []

        def dispatch(name: str, body: Callable[[AsyncSession], Awaitable[None]]) -> None:
            bodies.append(body)

        ensure = AsyncMock(side_effect=RuntimeError("недоступен") if failed else None)
        recover, orphans, cache = AsyncMock(), AsyncMock(), AsyncMock()
        logger = Mock()
        monkeypatch.setattr(periodic, "_run_periodic", dispatch)
        monkeypatch.setattr(periodic, "logger", logger)
        monkeypatch.setattr(periodic, "ensure_persistent_services", ensure)
        monkeypatch.setattr(periodic, "recover_runs", recover)
        monkeypatch.setattr(test_admission, "recover_orphans", orphans)
        monkeypatch.setattr(periodic, "cleanup_build_cache", cache)
        monkeypatch.setattr(maintenance_tasks, "purge_orphaned_docker_containers", AsyncMock())
        monkeypatch.setattr(maintenance_tasks, "purge_orphaned_session_containers", AsyncMock())
        context = AsyncMock()
        monkeypatch.setattr(periodic, "redis_connection", lambda: context)
        periodic.purge_orphaned_docker_containers.run()
        assert len(bodies) == 1
        await bodies[0](AsyncMock())
        ensure.assert_awaited_once()
        recover.assert_awaited_once()
        orphans.assert_awaited_once()
        cache.assert_awaited_once()
        assert logger.warning.called == failed
