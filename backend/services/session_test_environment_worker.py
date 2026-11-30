"""
Асинхронное управление тестовыми окружениями в воркере Tracker.

Docker-утилита остаётся самостоятельной и не импортирует зависимости backend.
"""

from __future__ import annotations

import asyncio
import uuid
from threading import Event
from typing import TYPE_CHECKING, Any

from app_logging.config import get_logger
from services import session_test_environment as environment
from services.distributed_lock import wait_for_lock
from services.session_heartbeat import is_session_alive

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger("session_test_environment")
ENVIRONMENT_LOCK_TTL_SECONDS = 900


def environment_lock_key(task_id: uuid.UUID) -> str:
    return f"test-environment:{task_id}"


async def run_environment_operation(
    task_id: uuid.UUID,
    services: str | None = None,
) -> dict[str, Any]:
    """
    Keep the caller's lock until the thread stops, even after repeated cancellation.
    """
    stop = Event()
    resources: list[tuple[str, str]] = []

    async def rollback() -> dict[str, Any]:
        await asyncio.to_thread(environment.rollback_environment, task_id, resources)
        return {}

    async def operation() -> dict[str, Any]:
        if services is None:
            await asyncio.to_thread(environment.cleanup_environment, task_id)
            return {"cleanup_status": "done"}
        return await asyncio.to_thread(
            environment.prepare_environment,
            task_id,
            services,
            stop=stop,
            resources=resources,
        )

    work = asyncio.create_task(operation())
    cancelled = False
    rolling_back = False
    while True:
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled = True
            stop.set()
            if work.cancelled():
                raise
        except environment.EnvironmentError as error:
            if cancelled:
                logger.warning(
                    "test_environment_cancelled",
                    task_id=str(task_id),
                    error=str(error),
                )
                raise asyncio.CancelledError from None
            raise
        else:
            if cancelled:
                if services is not None and not rolling_back:
                    # Cancellation can arrive after the final synchronous stop check.
                    rolling_back = True
                    work = asyncio.create_task(rollback())
                    continue
                raise asyncio.CancelledError
            return result


async def purge_orphaned_environments(redis_client: Redis) -> None:
    listing = await asyncio.to_thread(
        environment.docker,
        "network",
        "ls",
        "--filter",
        f"label={environment.ENV_LABEL}=1",
        "--format",
        "{{.Name}}",
    )
    for name in listing.splitlines():
        if not name.startswith(environment.PREFIX):
            continue
        try:
            task_id = uuid.UUID(name.removeprefix(environment.PREFIX))
        except ValueError:
            continue
        async with wait_for_lock(
            redis_client,
            environment_lock_key(task_id),
            ttl_seconds=ENVIRONMENT_LOCK_TTL_SECONDS,
            wait_seconds=0,
        ) as locked:
            if locked and not await is_session_alive(redis_client, task_id):
                await run_environment_operation(task_id)
