"""
Запись критичных событий в `app_logs` вне транзакции вызывающего кода (раздел 17.2 ТЗ).

Нужна там, где своей сессии БД нет или ей нельзя доверять — например, в
обработчике необработанного исключения API: сессия запроса к этому моменту
могла остаться в незавершённой транзакции. Сбой самой записи не должен
подменять исходную ошибку и задерживать ответ: запись ограничена по времени,
любая её ошибка (включая недоступную БД) только логируется в stdout.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.enums import AppLogLevel
from db.models.logs import AppLog
from db.session import async_session_factory

logger = get_logger("app_logs")

# Запись не должна заметно задерживать ответ, даже если БД не отвечает.
WRITE_TIMEOUT_SECONDS = 2.0


async def lock_log_source(session: AsyncSession, source: str) -> None:
    # Общий для процессов lock не зависит от Redis и сбрасывается с транзакцией.
    key = int.from_bytes(hashlib.sha256(source.encode()).digest()[:8], signed=True)
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(key)))


async def _insert(app_log: AppLog, *, repeat_after: timedelta | None = None) -> None:
    async with async_session_factory() as session:
        if repeat_after is not None:
            await lock_log_source(session, app_log.source)
            previous = await session.scalar(
                sa.select(AppLog)
                .where(AppLog.source == app_log.source, AppLog.task_id == app_log.task_id)
                .order_by(AppLog.created_at.desc(), AppLog.id.desc())
                .limit(1)
            )
            if (
                previous is not None
                and previous.level == app_log.level
                and previous.message == app_log.message
                and previous.context == app_log.context
                and datetime.now(UTC) - previous.created_at < repeat_after
            ):
                return
        session.add(app_log)
        await session.commit()


async def write_app_log(
    *,
    level: AppLogLevel,
    source: str,
    message: str,
    context: dict[str, Any],
    task_id: uuid.UUID | None = None,
    repeat_after: timedelta | None = None,
) -> None:
    app_log = AppLog(level=level, source=source, message=message, context=context, task_id=task_id)
    try:
        insert = (
            _insert(app_log)
            if repeat_after is None
            else _insert(app_log, repeat_after=repeat_after)
        )
        await asyncio.wait_for(insert, timeout=WRITE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — сбой записи (БД недоступна, таймаут) не роняет вызывающий код
        logger.error("app_log_write_failed", source=source, error=repr(exc))
