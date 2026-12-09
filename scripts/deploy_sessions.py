"""
Проверка работы и пересоздание ожидающих сессий при обновлении Tracker.
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from dataclasses import dataclass, field

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import ManualRequestStatus, TaskStatus
from db.models.prompts import TaskManualRequestQueue
from db.models.tasks import Task
from db.session import async_session_factory
from services import maintenance
from services.container_monitor import run_docker, stop_task_session_containers
from services.maintenance import maintenance_active
from services.redis_connection import redis_connection
from services.session_heartbeat import is_session_alive
from services.task_status import (
    SESSION_ACTIVE_STATUSES,
    can_restore_paused_session,
    pending_pipeline_plan,
    pending_pipeline_question,
)
from tasks.session_worker import restore_paused_task

RECOVERY_TIMEOUT_SECONDS = 120
RECOVERY_POLL_SECONDS = 2

RECOVERY_TTL_SECONDS = 3600
WORKER_STOP_SECONDS = 10
STOP_PHASE_TIMEOUT_SECONDS = 120
_ACTION_COUNT = "count"
_ACTION_STOP = "stop"
_ACTION_RECOVER = "recover"
_CHAT_TABLE_EXISTS_SQL = "SELECT to_regclass('public.chats') IS NOT NULL"
_CHAT_COUNT_SQL = "SELECT count(*) FROM chats WHERE generation_status IN ('running', 'stopping')"
_TEST_RUN_COUNT_SQL = (
    "SELECT count(*) FROM test_runs WHERE status IN "
    "('queued','awaiting_limit','agent','preparing','running','retrying')"
)


@dataclass
class DeploymentState:
    blockers: int = 0
    waiting: list[uuid.UUID] = field(default_factory=list)


async def deployment_state(db: AsyncSession) -> DeploymentState:
    state = DeploymentState()
    busy_manual = set(
        await db.scalars(
            sa.select(TaskManualRequestQueue.task_id).where(
                TaskManualRequestQueue.status.in_(
                    (ManualRequestStatus.PROCESSING, ManualRequestStatus.INJECTED)
                ),
            )
        )
    )
    tasks = (
        await db.scalars(
            sa.select(Task).where(
                sa.or_(
                    Task.status.in_(SESSION_ACTIVE_STATUSES),
                    getattr(Task, "chat_active", sa.false()).is_(True),
                    Task.id.in_(busy_manual),
                )
            )
        )
    ).all()
    for task in tasks:
        if getattr(task, "chat_active", False) or task.id in busy_manual:
            state.blockers += 1
            continue
        recoverable = await can_restore_paused_session(db, task)
        if task.status == TaskStatus.PLAN_REVIEW:
            log = await pending_pipeline_plan(db, task)
            recoverable = log is not None
        elif task.status == TaskStatus.AWAITING_INPUT:
            log = await pending_pipeline_question(db, task)
            recoverable = log is not None
        # Прежний воркер не знает общий допуск: первое обновление только без сессий.
        recoverable = recoverable and hasattr(maintenance, "admission_lock")
        if recoverable:
            state.waiting.append(task.id)
        else:
            state.blockers += 1
    if await db.scalar(sa.text(_CHAT_TABLE_EXISTS_SQL)):
        state.blockers += int(await db.scalar(sa.text(_CHAT_COUNT_SQL)) or 0)
    state.blockers += int(await db.scalar(sa.text(_TEST_RUN_COUNT_SQL)) or 0)
    return state


async def recover_sessions(redis: Redis) -> None:
    if not await redis.hexists(maintenance.RECOVERY_KEY, maintenance.RECOVERY_MANIFEST_FIELD):
        raise RuntimeError("Потерян список сессий для восстановления")
    pending = {
        uuid.UUID(value.decode() if isinstance(value, bytes) else value)
        for value in await redis.hkeys(maintenance.RECOVERY_KEY)
        if value
        not in (
            maintenance.RECOVERY_MANIFEST_FIELD,
            maintenance.RECOVERY_MANIFEST_FIELD.encode(),
        )
    }
    deadline = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
    while pending:
        for task_id in list(pending):
            value = await redis.hget(maintenance.RECOVERY_KEY, str(task_id))
            if value in (
                maintenance.RECOVERY_READY,
                maintenance.RECOVERY_READY.encode(),
            ):
                pending.remove(task_id)
                continue
            # Повтор нужен, если старый heartbeat ещё не истёк при первой доставке.
            if not await is_session_alive(redis, task_id):
                restore_paused_task.delay(str(task_id))
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Не восстановлены сессии: " + ", ".join(map(str, pending)))
        await asyncio.sleep(RECOVERY_POLL_SECONDS)
    await redis.delete(maintenance.RECOVERY_KEY)


async def stop_sessions(*, db: AsyncSession, redis: Redis, workers: list[str]) -> None:
    async with (
        asyncio.timeout(STOP_PHASE_TIMEOUT_SECONDS),
        maintenance.admission_lock(exclusive=True),
    ):
        state = await deployment_state(db)
        if state.blockers:
            raise RuntimeError(f"Обновление заблокировано: выполняется работ: {state.blockers}")
        await run_docker("stop", "--time", str(WORKER_STOP_SECONDS), *workers, check=True)
        await redis.delete(maintenance.RECOVERY_KEY)
        await redis.hset(
            maintenance.RECOVERY_KEY,
            maintenance.RECOVERY_MANIFEST_FIELD,
            maintenance.RECOVERY_MANIFEST_VALUE,
        )
        await redis.expire(maintenance.RECOVERY_KEY, RECOVERY_TTL_SECONDS)
        if state.waiting:
            await redis.hset(
                maintenance.RECOVERY_KEY,
                mapping={str(key): maintenance.RECOVERY_PENDING for key in state.waiting},
            )
            await redis.expire(maintenance.RECOVERY_KEY, RECOVERY_TTL_SECONDS)
        for task_id in state.waiting:
            await stop_task_session_containers(task_id)


async def main(action: str, workers: list[str] | None = None) -> None:
    async with redis_connection() as redis, async_session_factory() as db:
        if action == _ACTION_RECOVER:
            if await maintenance_active(redis):
                raise RuntimeError("Восстановление отложено до завершения обслуживания")
            await recover_sessions(redis)
            return
        if not await maintenance_active(redis):
            raise RuntimeError("Перед проверкой деплоя включите режим обслуживания")
        if action == _ACTION_COUNT:
            print((await deployment_state(db)).blockers)
        elif action == _ACTION_STOP:
            if not workers:
                raise RuntimeError("Не найден контейнер воркера сессий")
            await stop_sessions(db=db, redis=redis, workers=workers)
        else:
            raise ValueError("Неизвестная операция деплоя")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2:]))
