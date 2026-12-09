"""Автоскрытие неактивных переписок по личному сроку пользователя."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.chat_generation import ACTIVE_GENERATION

BATCH_SIZE = 100


async def hide_inactive_chats(db: AsyncSession, *, now: datetime) -> int:
    latest = (
        sa.select(sa.func.max(ChatMessage.created_at))
        .where(ChatMessage.chat_id == Chat.id, ChatMessage.deleted.is_(False))
        .correlate(Chat)
        .scalar_subquery()
    )
    # Не используем updated_at: синхронизация и просмотр не являются сообщениями.
    inactive_days = sa.extract("epoch", now - sa.func.coalesce(latest, Chat.created_at)) / 86400
    count = 0
    while True:
        ids = list(
            await db.scalars(
                sa.select(Chat.id)
                .join(User, User.id == Chat.user_id)
                .where(
                    User.chat_auto_hide_days > 0,
                    Chat.hidden.is_(False),
                    inactive_days >= User.chat_auto_hide_days,
                    Chat.generation_status.not_in(ACTIVE_GENERATION),
                    sa.or_(
                        Chat.delivery_status.is_(None),
                        Chat.delivery_status.not_in(("sending", "unknown")),
                    ),
                    sa.func.trim(Chat.draft) == "",
                    sa.func.trim(Chat.reply_prompt) == "",
                )
                .order_by(Chat.id)
                .limit(BATCH_SIZE)
                .with_for_update(of=Chat, skip_locked=True)
            )
        )
        if not ids:
            break
        await db.execute(
            sa.update(Chat)
            .where(Chat.id.in_(ids))
            .values(hidden=True, hidden_at=now, updated_at=Chat.updated_at)
        )
        await db.commit()
        count += len(ids)
    return count
