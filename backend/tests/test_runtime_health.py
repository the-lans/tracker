"""
Замеры доступны при сбое DNS/Redis и не содержат реквизитов подключения.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from redis.exceptions import ConnectionError
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging import app_logs
from db.models.enums import AppLogLevel
from db.models.logs import AppLog
from services import runtime_health
from tests.test_plan_mode import _non_closing_session_factory


class TestRuntimeHealth:
    def test_host_pressure(self, tmp_path: Path) -> None:
        (tmp_path / "loadavg").write_text("2.5 1.0 0.5 1/100 123")
        (tmp_path / "meminfo").write_text(
            "MemAvailable: 524288 kB\nSwapTotal: 1048576 kB\nSwapFree: 262144 kB\n"
        )
        (tmp_path / "pressure").mkdir()
        for resource in ("cpu", "memory", "io"):
            (tmp_path / "pressure" / resource).write_text("some avg10=12.34 avg60=2.0 total=100\n")
        sample = runtime_health.host_pressure(tmp_path)
        assert sample == {
            "load_1m": 2.5,
            "mem_available_mb": 512,
            "swap_used_mb": 768,
            "cpu_pressure_avg10": 12.34,
            "memory_pressure_avg10": 12.34,
            "io_pressure_avg10": 12.34,
        }

    def test_missing_proc_is_not_an_error(self, tmp_path: Path) -> None:
        assert all(value is None for value in runtime_health.host_pressure(tmp_path).values())

    @pytest.mark.parametrize("dns_failure", [False, True])
    @pytest.mark.parametrize("redis_failure", [False, True])
    async def test_independent_probes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dns_failure: bool,
        redis_failure: bool,
    ) -> None:
        monkeypatch.setenv("REDIS_URL", "redis://:private-password@redis:6379/0")
        lookup = AsyncMock(
            side_effect=socket.gaierror("DNS") if dns_failure else None, return_value=[]
        )
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        monkeypatch.setattr(runtime_health, "host_pressure", lambda: {"load_1m": 1})
        persisted = AsyncMock()
        monkeypatch.setattr(runtime_health, "write_app_log", persisted)
        redis = AsyncMock()
        if redis_failure:
            redis.ping.side_effect = ConnectionError("redis://:private-password@redis:6379/0")
        sample = await runtime_health.observe_runtime_health(redis)
        assert sample["dns_ok"] is not dns_failure
        assert sample["redis_ok"] is not redis_failure
        assert sample["dns_ms"] >= 0 and sample["redis_ms"] >= 0
        redis.ping.assert_awaited_once()
        lookup.assert_awaited_once_with("redis", None, type=socket.SOCK_STREAM)
        assert "private-password" not in json.dumps(sample)
        assert "private-password" not in str(persisted.call_args)
        assert persisted.call_args.kwargs["level"] is (
            AppLogLevel.WARNING if dns_failure or redis_failure else AppLogLevel.INFO
        )

    async def test_dns_timeout_still_records_ping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def stalled(*_args: object, **_kwargs: object) -> None:
            await asyncio.sleep(10)

        monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", stalled)
        monkeypatch.setattr(runtime_health, "PROBE_TIMEOUT_SECONDS", 0.001)
        monkeypatch.setattr(runtime_health, "write_app_log", AsyncMock())
        sample = await runtime_health.observe_runtime_health(AsyncMock())
        assert sample["dns_ok"] is False and sample["redis_ok"] is True
        assert sample["dns_error_type"] == "TimeoutError"

    async def test_failure_history(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("REDIS_URL", "redis://:private-password@redis:6379/0")
        monkeypatch.setattr(
            asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=socket.gaierror("DNS"))
        )
        monkeypatch.setattr(
            app_logs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        redis = AsyncMock()
        redis.ping.side_effect = ConnectionError("private-password")
        sample = await runtime_health.observe_runtime_health(redis)
        row = await db_session.scalar(
            sa.select(AppLog).where(AppLog.source == "runtime_health").limit(1)
        )
        assert row is not None
        assert row.context == sample
        assert row.level is AppLogLevel.WARNING
        assert "private-password" not in json.dumps(row.context)
