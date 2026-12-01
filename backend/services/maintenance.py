"""
Флаг обслуживания на время обновления сервера (раздел 20.6 ТЗ).

`deploy/install.sh --update` ставит ключ `maintenance:deploy` с TTL перед
ожиданием живых сессий и снимает его в конце обновления (и при ошибке).
Пока ключ стоит, запуск, перезапуск и автозапуск задачи отвечают 503, а
воркер сессий не берёт задачи из `queued`: они остаются в очереди и
стартуют после перезапуска сервисов.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import sqlalchemy as sa
from redis.exceptions import RedisError

from app_logging.config import get_logger
from db.session import engine
from services.errors import ServiceUnavailableError
from services.redis_connection import redis_connection

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger("maintenance")

# То же имя ключа ставит и снимает `deploy/install.sh` через redis-cli.
MAINTENANCE_KEY = "maintenance:deploy"
MAINTENANCE_MESSAGE = "Идёт обновление сервера, запустите задачу через несколько минут"


# Один ключ PostgreSQL для допуска работы и остановки сессий при деплое.
DEPLOY_ADMISSION_LOCK = 0x545241434B4552
RECOVERY_KEY = "maintenance:deploy:recovery"
RECOVERY_MANIFEST_FIELD = "_manifest"
RECOVERY_MANIFEST_VALUE = "1"
RECOVERY_PENDING = "pending"
RECOVERY_READY = "ready"
MAINTENANCE_POLL_SECONDS = 1
_ADMISSION_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '30s'"
_RECOVERY_READY_SCRIPT = (
    "if redis.call('hexists', KEYS[1], ARGV[1]) == 1 then "
    "return redis.call('hset', KEYS[1], ARGV[1], ARGV[2]) end return 0"
)


async def maintenance_active(redis_client: Redis) -> bool:
    try:
        return bool(await redis_client.exists(MAINTENANCE_KEY))
    except RedisError:
        # Флаг не прочитан — запуск не блокируется: без Redis задача всё равно
        # не стартует, а ложное «идёт обновление» сбило бы пользователя с толку.
        logger.warning("maintenance_flag_unavailable")
        return False


async def ensure_not_in_maintenance() -> None:
    async with redis_connection() as redis_client:
        if await maintenance_active(redis_client):
            raise ServiceUnavailableError(MAINTENANCE_MESSAGE)


async def wait_for_maintenance_end() -> None:
    """
    Не начинать новый ход из сохранённого ожидания во время обновления.
    """
    async with redis_connection() as redis_client:
        while await maintenance_active(redis_client):
            await asyncio.sleep(MAINTENANCE_POLL_SECONDS)


@asynccontextmanager
async def admission_lock(*, exclusive: bool = False) -> AsyncIterator[None]:
    """
    Транзакционная блокировка освобождается и при обрыве исполнителя.
    """
    function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    async with engine.begin() as connection:
        if exclusive:
            await connection.execute(sa.text(_ADMISSION_LOCK_TIMEOUT_SQL))
        await connection.execute(
            sa.text(f"SELECT {function}(:key)"), {"key": DEPLOY_ADMISSION_LOCK}
        )
        yield


@asynccontextmanager
async def work_admission(*, wait: bool = False) -> AsyncIterator[None]:
    """
    Проверка обслуживания и начало действия сериализованы с остановкой.
    """
    while True:
        # Быстрый отказ API; повторная проверка под блокировкой закрывает гонку.
        if wait:
            await wait_for_maintenance_end()
        else:
            await ensure_not_in_maintenance()
        async with admission_lock():
            async with redis_connection() as redis_client:
                active = await maintenance_active(redis_client)
            if not active:
                yield
                return
        if not wait:
            raise ServiceUnavailableError(MAINTENANCE_MESSAGE)
        await asyncio.sleep(MAINTENANCE_POLL_SECONDS)


async def mark_session_recovered(redis_client: Redis, task_id: uuid.UUID) -> None:
    """
    Готовность подтверждает владелец, а не отправитель задания Celery.
    """
    await redis_client.eval(
        _RECOVERY_READY_SCRIPT,
        1,
        RECOVERY_KEY,
        str(task_id),
        RECOVERY_READY,
    )
