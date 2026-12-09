"""
История нагрузки Docker-хоста и доступности Redis без секретов подключения.
"""

from __future__ import annotations

import asyncio
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import sqlalchemy as sa
from redis.exceptions import RedisError

from app_logging.app_logs import WRITE_TIMEOUT_SECONDS, lock_log_source
from app_logging.config import get_logger
from db.models.enums import AppLogLevel
from db.models.logs import AppLog
from db.session import async_session_factory

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger("runtime_health")
PROBE_TIMEOUT_SECONDS = 3.0
PROC_ROOT = Path("/proc")
REDIS_URL_ENV = "REDIS_URL"
KIB_PER_MIB = 1024
MILLISECONDS_PER_SECOND = 1000
LATENCY_DECIMALS = 2
HEALTH_REMINDER_INTERVAL = timedelta(minutes=30)
HEALTH_STATE_KEYS = ("dns_ok", "redis_ok", "dns_error_type", "redis_error_type")


def host_pressure(proc: Path = PROC_ROOT) -> dict[str, Any]:
    """
    В Linux /proc внутри контейнера показывает общую память и PSI Docker-хоста.
    """
    result: dict[str, Any] = {}
    try:
        result["load_1m"] = float((proc / "loadavg").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        result["load_1m"] = None
    try:
        memory = {}
        for line in (proc / "meminfo").read_text().splitlines():
            name, value = line.split(":", 1)
            memory[name] = int(value.split()[0])
        result["mem_available_mb"] = memory["MemAvailable"] / KIB_PER_MIB
        result["swap_used_mb"] = (memory["SwapTotal"] - memory["SwapFree"]) / KIB_PER_MIB
    except (OSError, ValueError, IndexError, KeyError):
        result.update(mem_available_mb=None, swap_used_mb=None)
    for resource in ("cpu", "memory", "io"):
        key = f"{resource}_pressure_avg10"
        try:
            line = (proc / "pressure" / resource).read_text().splitlines()[0]
            fields = dict(part.split("=", 1) for part in line.split()[1:])
            result[key] = float(fields["avg10"])
        except (OSError, ValueError, IndexError, KeyError):
            result[key] = None
    return result


async def observe_runtime_health(redis_client: Redis) -> dict[str, Any]:
    sample = await asyncio.to_thread(host_pressure)
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        host = urlsplit(os.environ[REDIS_URL_ENV]).hostname
        if not host:
            raise ValueError("Отсутствует имя Redis")
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        sample["dns_ok"] = True
    except (OSError, ValueError, KeyError, TimeoutError) as exc:
        sample.update(dns_ok=False, dns_error_type=type(exc).__name__)
    sample["dns_ms"] = round((loop.time() - started) * MILLISECONDS_PER_SECOND, LATENCY_DECIMALS)
    started = loop.time()
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            await redis_client.ping()
        sample["redis_ok"] = True
    except (RedisError, OSError, TimeoutError) as exc:
        # Только тип: сообщение Redis может содержать URL с паролем.
        sample.update(redis_ok=False, redis_error_type=type(exc).__name__)
    sample["redis_ms"] = round((loop.time() - started) * MILLISECONDS_PER_SECOND, LATENCY_DECIMALS)
    logger.debug("runtime_health_sample", **sample)
    await _record_health_event(sample)
    return sample


async def _record_health_event(sample: dict[str, Any]) -> None:
    healthy = sample["dns_ok"] and sample["redis_ok"]
    now = datetime.now(UTC)
    try:
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS), async_session_factory() as session:
            await lock_log_source(session, "runtime_health")
            previous = await session.scalar(
                sa.select(AppLog)
                .where(AppLog.source == "runtime_health")
                .order_by(AppLog.created_at.desc(), AppLog.id.desc())
                .limit(1)
            )
            previous_context = (
                previous.context if previous and isinstance(previous.context, dict) else {}
            )
            previous_healthy = previous_context.get("dns_ok") and previous_context.get("redis_ok")
            same_state = all(
                previous_context.get(key) == sample.get(key) for key in HEALTH_STATE_KEYS
            )
            if healthy and (previous is None or previous_healthy):
                return
            if (
                not healthy
                and previous is not None
                and same_state
                and now - previous.created_at < HEALTH_REMINDER_INTERVAL
            ):
                return
            message = (
                "Доступность DNS и Redis восстановлена"
                if healthy
                else "Сбой проверки доступности DNS или Redis"
            )
            session.add(
                AppLog(
                    level=AppLogLevel.INFO if healthy else AppLogLevel.WARNING,
                    source="runtime_health",
                    message=message,
                    context=sample,
                    created_at=now,
                )
            )
            await session.commit()
            if healthy:
                logger.info("runtime_health_recovered", **sample)
            else:
                logger.warning("runtime_health_failed", **sample)
    except Exception as exc:
        # Диагностика не должна останавливать обновление снимков контейнеров.
        logger.warning("runtime_health_log_failed", error_type=type(exc).__name__, **sample)
