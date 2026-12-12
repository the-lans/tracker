"""
Команды управления задачей: пауза, продолжение, остановка (раздел 7.3, 14.2 ТЗ),
переподключение моста `/remote-control` (раздел 6.5).

API не владеет сессией задачи — ею владеет долгоживущий Celery-таск
(архитектурное решение А плана реализации). Поэтому API лишь записывает
НАМЕРЕНИЕ в Redis и будит воркер сигналом (`services.task_signal`), а
исполняет команду только воркер: между нодами (пауза/остановка) или прямо
во время выполнения (остановка — через `run_stoppable`).

Ключи живут сутки: команда, которую так и не забрал ни один воркер
(задача упала раньше), не должна сработать через неделю при перезапуске —
воркер к тому же очищает команду при захвате задачи.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from enum import StrEnum
from typing import TYPE_CHECKING

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app_logging.config import get_logger
from services.task_signal import publish_task_signal, wait_for_task_signal

if TYPE_CHECKING:
    import uuid
    from collections.abc import Awaitable, Callable

    from redis.asyncio import Redis

logger = get_logger("task_control")

_COMMAND_TTL_SECONDS = 24 * 60 * 60
# Наблюдатель перепроверяет состояние не реже этого интервала, даже если
# сигнал потерялся (опубликован между проверкой и подпиской).
_STOP_POLL_SECONDS = 2.0
# Максимум 37,5 с с учётом I/O: меньше TTL владения сессией (90 с).
_CONTROL_RETRY_DELAYS = (0.5, 1.0, 2.0, 3.0, 5.0, 5.0)
_CONTROL_IO_TIMEOUT_SECONDS = 3.0


class TaskControlUnavailableError(RuntimeError):
    """
    Исчерпаны попытки связи с инфраструктурой управления задачей.
    """

    def __init__(self) -> None:
        super().__init__(
            "Инфраструктурный сбой Tracker: Redis недоступен, "
            "контроль остановки задачи потерян. "
            "Проверьте результат агента перед повторным запуском."
        )


async def _control_call[T](operation: Callable[[], Awaitable[T]], *, task_id: uuid.UUID) -> T:
    for attempt in range(len(_CONTROL_RETRY_DELAYS) + 1):
        try:
            async with asyncio.timeout(_CONTROL_IO_TIMEOUT_SECONDS):
                result = await operation()
            if attempt:
                logger.info(
                    "task_control_redis_recovered", task_id=str(task_id), attempts=attempt + 1
                )
            return result
        except (RedisConnectionError, RedisTimeoutError, TimeoutError) as exc:
            logger.warning(
                "task_control_redis_unavailable",
                task_id=str(task_id),
                attempt=attempt + 1,
                error_type=type(exc).__name__,
            )
            if attempt == len(_CONTROL_RETRY_DELAYS):
                raise TaskControlUnavailableError() from exc
            await asyncio.sleep(_CONTROL_RETRY_DELAYS[attempt])
    raise AssertionError("Недостижимая ветка повторов Redis")


class TaskControlCommand(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    INTERRUPT = "interrupt"


def _control_key(task_id: uuid.UUID) -> str:
    return f"task:{task_id}:control"


def _manual_stop_key(task_id: uuid.UUID, request_id: uuid.UUID) -> str:
    return f"task:{task_id}:stop:{request_id}"


def _bridge_reconnect_key(task_id: uuid.UUID) -> str:
    return f"task:{task_id}:reconnect"


# Решение о приоритете и запись — одна операция, включая параллельные API-запросы.
_REQUEST_SCRIPT = """
local current = redis.call('get', KEYS[1])
local command = ARGV[1]
local stop = ARGV[3]
local interrupt = ARGV[4]
local pause = ARGV[5]
if current == stop and command ~= stop then
    return 0
end
if current == interrupt and command == pause then
    return 0
end
redis.call('set', KEYS[1], command, 'EX', ARGV[2])
return 1
"""


async def request_task_control(
    redis_client: Redis,
    task_id: uuid.UUID,
    command: TaskControlCommand,
) -> None:
    accepted = await redis_client.eval(
        _REQUEST_SCRIPT,
        1,
        _control_key(task_id),
        command.value,
        _COMMAND_TTL_SECONDS,
        TaskControlCommand.STOP.value,
        TaskControlCommand.INTERRUPT.value,
        TaskControlCommand.PAUSE.value,
    )
    if not accepted:
        logger.info("task_control_ignored", task_id=str(task_id), command=command.value)
        return
    logger.info("task_control_requested", task_id=str(task_id), command=command.value)
    await publish_task_signal(redis_client, task_id)


async def read_task_control(redis_client: Redis, task_id: uuid.UUID) -> TaskControlCommand | None:
    raw = await redis_client.get(_control_key(task_id))
    if raw is None:
        return None
    value = raw.decode() if isinstance(raw, bytes) else str(raw)
    return TaskControlCommand(value)


async def clear_task_control(redis_client: Redis, task_id: uuid.UUID) -> None:
    await redis_client.delete(_control_key(task_id))


# Удаляет ключ, только если в нём всё ещё ожидаемая команда — атомарно,
# чтобы не стереть `stop`, записанный между чтением и удалением.
_CONSUME_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def consume_task_control(
    redis_client: Redis,
    task_id: uuid.UUID,
    command: TaskControlCommand,
) -> bool:
    """Забирает команду ``command``; `False` — её уже заменила другая."""
    deleted = await redis_client.eval(
        _CONSUME_SCRIPT,
        1,
        _control_key(task_id),
        command.value,
    )
    return bool(deleted)


async def request_bridge_reconnect(redis_client: Redis, task_id: uuid.UUID) -> None:
    """
    Кнопка «Переподключить удалённую сессию» (раздел 6.5): отдельный ключ,
    а не команда в `task:{id}:control` — переподключение не отменяет
    запрошенные пауза или остановка.
    """
    await redis_client.set(_bridge_reconnect_key(task_id), "1", ex=_COMMAND_TTL_SECONDS)
    logger.info("bridge_reconnect_requested", task_id=str(task_id))
    await publish_task_signal(redis_client, task_id)


async def consume_bridge_reconnect(redis_client: Redis, task_id: uuid.UUID) -> bool:
    """Забирает запрос переподключения; `True` — он был."""
    return bool(await redis_client.delete(_bridge_reconnect_key(task_id)))


async def request_manual_stop(
    redis_client: Redis,
    task_id: uuid.UUID,
    request_id: uuid.UUID,
) -> None:
    """Кнопка ■ для выполняющегося ручного запроса (раздел 7.3)."""
    await redis_client.set(_manual_stop_key(task_id, request_id), "1", ex=_COMMAND_TTL_SECONDS)
    logger.info("manual_stop_requested", task_id=str(task_id), request_id=str(request_id))
    await publish_task_signal(redis_client, task_id)


async def is_manual_stop_requested(
    redis_client: Redis,
    task_id: uuid.UUID,
    request_id: uuid.UUID,
) -> bool:
    return bool(await redis_client.exists(_manual_stop_key(task_id, request_id)))


async def clear_manual_stop(
    redis_client: Redis,
    task_id: uuid.UUID,
    request_id: uuid.UUID,
) -> None:
    await redis_client.delete(_manual_stop_key(task_id, request_id))


async def run_stoppable[T](
    execution: Awaitable[T],
    *,
    redis_client: Redis,
    task_id: uuid.UUID,
    is_stop_requested: Callable[[], Awaitable[bool]],
    on_stop: Callable[[], Awaitable[None]],
) -> T | None:
    """
    Выполняет ``execution``, пока не запрошена остановка.

    ``None`` — выполнение остановлено: корутина отменена, затем вызван
    ``on_stop`` (прерывание хода сессии — после отмены, потому что
    `ClaudeCodeSession` держит мьютекс до конца хода, раздел 6.2).
    Если остановка запрошена ещё до старта, выполнение не начинается вовсе
    и ``on_stop`` не вызывается — прерывать нечего.
    """
    try:
        stopped = await _control_call(is_stop_requested, task_id=task_id)
    except BaseException:
        if isinstance(execution, Coroutine):
            execution.close()
        raise
    if stopped:
        if isinstance(execution, Coroutine):
            execution.close()
        logger.info("execution_skipped_stop_requested", task_id=str(task_id))
        return None
    execution_task = asyncio.ensure_future(execution)

    async def watch() -> None:
        async def wait_signal() -> bool:
            return await wait_for_task_signal(redis_client, task_id, timeout=_STOP_POLL_SECONDS)

        while not await _control_call(is_stop_requested, task_id=task_id):
            try:
                async with asyncio.timeout(_CONTROL_IO_TIMEOUT_SECONDS):
                    await wait_signal()
            except (RedisConnectionError, RedisTimeoutError, TimeoutError) as exc:
                # Pub/sub только ускоряет проверку: команду читаем напрямую.
                logger.warning(
                    "task_control_signal_unavailable",
                    task_id=str(task_id),
                    error_type=type(exc).__name__,
                )
                await asyncio.sleep(_STOP_POLL_SECONDS)

    watcher = asyncio.ensure_future(watch())
    try:
        await asyncio.wait({execution_task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if execution_task.done():
            # Готовый ответ не зависит от состояния наблюдателя и его очистки.
            return execution_task.result()
        try:
            watcher.result()
        except Exception:
            execution_task.cancel()
            await asyncio.gather(execution_task, return_exceptions=True)
            try:
                await on_stop()
            except Exception:
                # Callback может упасть в SDK, БД или пользовательском обработчике;
                # вторичная ошибка не должна скрыть потерю контроля остановки.
                logger.exception("task_control_abort_failed", task_id=str(task_id))
            raise
        execution_task.cancel()
        await asyncio.gather(execution_task, return_exceptions=True)
        logger.info("execution_stopped_by_user", task_id=str(task_id))
        await on_stop()
        return None
    finally:
        execution_task.cancel()
        watcher.cancel()
        await asyncio.gather(execution_task, watcher, return_exceptions=True)
