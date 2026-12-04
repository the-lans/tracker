"""Работа с личными чатами."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.access import get_personal_or_404
from services.errors import ConflictError, NotFoundError


async def get_chat(db: AsyncSession, *, user: User, chat_id: uuid.UUID) -> Chat:
    return await get_personal_or_404(db, Chat, chat_id, user=user, not_found="Чат не найден")


async def list_chats(
    db: AsyncSession, *, user: User, search: str, include_hidden: bool = False
) -> list[Chat]:
    query = sa.select(Chat).where(Chat.user_id == user.id)
    if not include_hidden:
        query = query.where(Chat.hidden.is_(False))
    if search:
        message_match = sa.exists(
            sa.select(ChatMessage.id).where(
                ChatMessage.chat_id == Chat.id,
                sa.or_(
                    ChatMessage.content.icontains(search, autoescape=True),
                    ChatMessage.local_prompt.icontains(search, autoescape=True),
                ),
            )
        )
        query = query.where(sa.or_(Chat.title.icontains(search, autoescape=True), message_match))
    return list((await db.scalars(query.order_by(Chat.updated_at.desc(), Chat.id))).all())


async def set_visibility(db: AsyncSession, *, user: User, chat_id: uuid.UUID, hidden: bool) -> Chat:
    # Та же блокировка используется обработчиком Slack; последнее действие не теряется.
    chat = await db.scalar(
        sa.select(Chat)
        .where(
            Chat.id == chat_id,
            Chat.user_id == user.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.hidden != hidden:
        await db.execute(
            sa.update(Chat)
            .where(Chat.id == chat.id)
            .values(
                hidden=hidden,
                hidden_at=sa.func.clock_timestamp() if hidden else Chat.hidden_at,
                updated_at=Chat.updated_at,
            )
        )
    await db.commit()
    await db.refresh(chat)
    return chat


async def create_chat(db: AsyncSession, *, user: User, title: str) -> Chat:
    chat = Chat(id=uuid.uuid4(), user_id=user.id, title=title, draft="")
    db.add(chat)
    await db.commit()
    await db.refresh(chat)
    return chat


async def list_messages(db: AsyncSession, *, chat: Chat) -> list[ChatMessage]:
    query = (
        sa.select(ChatMessage)
        .where(ChatMessage.chat_id == chat.id)
        .order_by(ChatMessage.received_at, ChatMessage.id)
    )
    return list((await db.scalars(query)).all())


async def add_local_message(
    db: AsyncSession, *, chat: Chat, author: str, content: str
) -> ChatMessage:
    locked = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ConflictError("Чат больше не существует")
    if locked.slack_team_id is not None:
        raise ConflictError("История Slack-чата обновляется из Slack")
    message = ChatMessage(id=uuid.uuid4(), chat_id=locked.id, author=author, content=content)
    db.add(message)
    locked.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(message)
    return message


async def save_draft(db: AsyncSession, *, chat: Chat, draft: str) -> Chat:
    locked = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ConflictError("Чат больше не существует")
    if locked.generation_status in ("queued", "running", "awaiting_limit"):
        raise ConflictError("Дождитесь завершения генерации ответа")
    locked.draft = draft
    await db.commit()
    await db.refresh(locked)
    return locked


async def send_draft(db: AsyncSession, *, user: User, chat: Chat) -> ChatMessage | None:
    # Блокировка не позволяет двум запросам отправить один черновик дважды.
    locked = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None or not locked.draft.strip():
        return None
    if locked.generation_status in ("queued", "running", "awaiting_limit"):
        raise ConflictError("Дождитесь завершения генерации ответа")
    message = ChatMessage(id=uuid.uuid4(), chat_id=chat.id, author=user.email, content=locked.draft)
    db.add(message)
    locked.draft = ""
    await db.commit()
    await db.refresh(message)
    return message
