"""Очередь подготовки ответов в чатах."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app_logging.config import get_logger
from db.models.chats import Chat, ChatMessage
from db.session import async_session_factory
from services.chat_generation import execute_generation
from services.chat_generation_control import finish_stop
from services.errors import ServiceUnavailableError
from services.maintenance import maintenance_active
from services.redis_connection import redis_connection
from tasks.async_runner import run_with_fresh_pool
from tasks.celery_app import celery_app

logger = get_logger("chat_generation")


@celery_app.task(name="generate_chat_reply")  # type: ignore[untyped-decorator]
def generate_chat_reply(chat_id: str, generation_id: str) -> None:
    run_with_fresh_pool(_generate(uuid.UUID(chat_id), uuid.UUID(generation_id)))


async def _generate(chat_id: uuid.UUID, generation_id: uuid.UUID) -> None:
    async with redis_connection() as redis:
        if await maintenance_active(redis):
            # Состояние остаётся queued/awaiting_limit; восстановление поставит
            # задачу снова после окончания обслуживания.
            return
    try:
        retry_at = await execute_generation(chat_id, generation_id)
    except ServiceUnavailableError:
        # Обслуживание могло начаться после быстрой проверки выше.
        return
    if retry_at is not None:
        delay = max(1, (retry_at - datetime.now(UTC)).total_seconds())
        generate_chat_reply.apply_async(args=[str(chat_id), str(generation_id)], countdown=delay)


async def recover_chat_generations() -> None:
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        await db.execute(
            sa.update(Chat)
            .where(
                Chat.generation_status == "running",
                Chat.generation_started_at < now - timedelta(minutes=3),
            )
            .values(
                generation_status="failed",
                generation_error="Воркер генерации потерял связь",
                generation_started_at=None,
            )
        )
        await db.execute(
            sa.update(ChatMessage)
            .where(
                sa.or_(
                    ChatMessage.id.in_(
                        sa.select(Chat.generation_id).where(Chat.generation_status == "failed")
                    ),
                    ChatMessage.parent_generation_id.in_(
                        sa.select(Chat.generation_id).where(Chat.generation_status == "failed")
                    ),
                ),
                ChatMessage.local_status.in_(("queued", "running", "awaiting_limit", "injecting")),
            )
            .values(local_status="failed", local_error="Воркер генерации потерял связь")
        )
        stopping = (
            await db.execute(
                sa.select(Chat.id, Chat.generation_id)
                .where(
                    Chat.generation_status == "stopping",
                    sa.or_(
                        Chat.generation_started_at.is_(None),
                        Chat.generation_started_at < now - timedelta(minutes=3),
                    ),
                )
                .limit(200)
            )
        ).all()
        for chat_id, generation_id in stopping:
            if generation_id is not None:
                try:
                    await finish_stop(db, chat_id=chat_id, generation_id=generation_id)
                except Exception:
                    await db.rollback()
                    logger.warning("chat_stop_pending", chat_id=str(chat_id))
        ready = (
            await db.execute(
                sa.select(Chat.id, Chat.generation_id)
                .where(
                    Chat.generation_id.is_not(None),
                    sa.or_(
                        Chat.generation_status == "queued",
                        sa.and_(
                            Chat.generation_status == "awaiting_limit",
                            sa.or_(
                                Chat.generation_next_attempt_at.is_(None),
                                Chat.generation_next_attempt_at <= now,
                            ),
                        ),
                    ),
                )
                .limit(200)
            )
        ).all()
        await db.commit()
    for chat_id, generation_id in ready:
        if generation_id is not None:
            generate_chat_reply.delay(str(chat_id), str(generation_id))
