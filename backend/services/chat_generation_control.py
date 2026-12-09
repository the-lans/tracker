"""Остановка конкретного запуска чата без перезапуска воркера."""

import asyncio
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.chat_followups import settle_followups
from services.container_monitor import run_docker
from services.errors import ConflictError, NotFoundError

ACTIVE_GENERATION = ("queued", "running", "awaiting_limit", "stopping")
STOP_MESSAGE = "Генерация остановлена пользователем"
STOP_POLL_SECONDS = 2
CONTAINER_STOP_TIMEOUT_SECONDS = 10


class ChatGenerationStopped(Exception):
    """Владелец запросил остановку текущего запуска."""


async def request_stop(
    db: AsyncSession, *, user: User, chat_id: uuid.UUID, generation_id: uuid.UUID
) -> Chat:
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.generation_id != generation_id:
        raise ConflictError("Этот запуск уже завершён; обновите чат")
    if chat.generation_status in ACTIVE_GENERATION:
        running = chat.generation_status in ("running", "stopping")
        chat.generation_status = "stopping" if running else "stopped"
        chat.generation_next_attempt_at = None
        chat.generation_error = None if running else STOP_MESSAGE
        if not running:
            chat.generation_started_at = None
            chat.generation_draft_snapshot = None
        await settle_followups(
            db, chat_id=chat_id, generation_id=generation_id, status="stopped", error=None
        )
        await db.execute(
            sa.update(ChatMessage)
            .where(ChatMessage.chat_id == chat_id, ChatMessage.id == generation_id)
            .values(local_status=chat.generation_status, local_error=None)
        )
    await db.commit()
    await db.refresh(chat)
    return chat


async def finish_stop(db: AsyncSession, *, chat_id: uuid.UUID, generation_id: uuid.UUID) -> bool:
    # Блокировка не позволяет запустить новую сессию до подтверждения остановки.
    chat = await db.scalar(
        sa.select(Chat)
        .where(
            Chat.id == chat_id,
            Chat.generation_id == generation_id,
            Chat.generation_status == "stopping",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        return False
    try:
        async with asyncio.timeout(CONTAINER_STOP_TIMEOUT_SECONDS):
            args = ("ps", "--all", "--quiet", "--filter", f"label=tracker.chat={chat_id}")
            ids = (await run_docker(*args, check=True)).split()
            if ids:
                # CLI мог удалить контейнер между ps и rm; итог подтверждает повторный ps.
                await run_docker("rm", "--force", *ids)
            if (await run_docker(*args, check=True)).strip():
                raise RuntimeError("Контейнеры чата ещё выполняются")
    except Exception:
        chat.generation_error = (
            "Остановка ещё не подтверждена: не удалось остановить контейнеры. "
            "Tracker повторит попытку автоматически."
        )
        await db.commit()
        raise
    chat.generation_draft_snapshot = None
    chat.generation_status = "stopped"
    chat.generation_started_at = None
    chat.generation_next_attempt_at = None
    chat.generation_error = STOP_MESSAGE
    await db.execute(
        sa.update(ChatMessage)
        .where(ChatMessage.chat_id == chat_id, ChatMessage.id == generation_id)
        .values(local_status="stopped", local_error=None)
    )
    await db.commit()
    return True
