"""
Монотонные границы: чтение старого снимка не скрывает новые сообщения.
"""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from services.chat_history_policy import visible_message


async def mark_unread(db: AsyncSession, chat: Chat, at: datetime) -> None:
    await db.execute(
        sa.update(Chat)
        .where(Chat.id == chat.id)
        .values(
            unread_at=sa.func.greatest(Chat.unread_at, at),
            updated_at=sa.func.greatest(Chat.updated_at, at),
        )
    )


async def mark_read(db: AsyncSession, chat: Chat, at: datetime) -> None:
    await db.execute(
        sa.update(Chat)
        .where(Chat.id == chat.id, Chat.unread_at.is_not(None))
        .values(
            read_at=sa.func.greatest(Chat.read_at, sa.func.least(at, Chat.unread_at)),
            updated_at=Chat.updated_at,
        )
    )
    await db.commit()
    await db.refresh(chat)


async def expired_unread_at(
    db: AsyncSession, chat: Chat, cutoff: datetime | None
) -> datetime | None:
    if cutoff is None or chat.unread_at is None or chat.unread_at == chat.response_completed_at:
        return None
    present = await db.scalar(
        sa.select(
            sa.exists(
                sa.select(ChatMessage.id)
                .join(Chat, Chat.id == ChatMessage.chat_id)
                .where(
                    ChatMessage.chat_id == chat.id,
                    ChatMessage.received_at == chat.unread_at,
                    visible_message(cutoff),
                )
            )
        )
    )
    return None if present else chat.unread_at
