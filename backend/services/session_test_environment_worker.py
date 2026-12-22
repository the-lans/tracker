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
from services import test_admission
from services.distributed_lock import wait_for_lock
from services.session_heartbeat import is_session_alive
from services.test_resources import MIB, memory_bytes
from services.test_service_pool import read_json, root, write_json

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger("session_test_environment")
ENVIRONMENT_LOCK_TTL_SECONDS = 900
ENVIRONMENT_MEMORY_RESERVE = 512 * MIB
RESOURCE_RETRY_SECONDS = 5


def environment_lock_key(task_id: uuid.UUID) -> str:
    return f"test-environment:{task_id}"


async def run_environment_operation(
    task_id: uuid.UUID,
    services: str | None = None,
) -> dict[str, Any]:
    """
    Keep the caller's lock until the thread stops, even after repeated cancellation.
    """
    # test_runs импортирует test_agent, который использует этот модуль.
    from services.test_runs import docker_command

    previous_ticket = read_json(root() / "tickets.json").get(str(task_id))
    if services is not None:
        requested = list(dict.fromkeys(part.strip() for part in services.split(",")))
        if not requested or any(role not in environment.SERVICES for role in requested):
            raise environment.EnvironmentError("Укажите mysql,postgres,redis")
        estimate = (
            sum(memory_bytes(environment.SERVICES[role]["memory"]) for role in requested)
            + ENVIRONMENT_MEMORY_RESERVE
        )
        ticket, reason = await test_admission.acquire(
            docker=docker_command,
            run_id=task_id,
            profile={
                "_environment": True,
                "memory_reservation_mb": estimate // MIB,
            },
            build=False,
        )
        if ticket is None:
            return {
                "status": "waiting_resources",
                "reason": reason,
                "retry_after_seconds": RESOURCE_RETRY_SECONDS,
            }

    stop = Event()
    resources: list[tuple[str, str]] = []

    async def rollback() -> dict[str, Any]:
        await asyncio.to_thread(environment.rollback_environment, task_id, resources)
        if previous_ticket:
            async with test_admission.control_lock():
                tickets = read_json(root() / "tickets.json")
                tickets[str(task_id)] = previous_ticket
                write_json(root() / "tickets.json", tickets)
        else:
            await test_admission.release(task_id)
        return {}

    async def operation() -> dict[str, Any]:
        if services is None:
            await asyncio.to_thread(environment.cleanup_environment, task_id)
            await test_admission.release(task_id)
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
            if services is not None:
                try:
                    remaining = await asyncio.to_thread(
                        environment.inspect_owned,
                        "network",
                        environment.network_name(task_id),
                        task_id,
                    )
                except environment.EnvironmentError:
                    pass  # состояние не подтверждено: резерв остаётся до уборки
                else:
                    if remaining is None:
                        await test_admission.release(task_id)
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

    tickets = read_json(root() / "tickets.json")
    pending = [
        environment.network_name(uuid.UUID(key))
        for key, ticket in tickets.items()
        if ticket.get("kind") == "environment"
    ]
    for name in set(listing.splitlines() + pending):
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
