"""Единые границы доступности Slack-истории для загрузки, API и модели."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.settings import (
    DEFAULT_CHAT_DIRECT_HISTORY_DAYS,
    SYSTEM_SETTINGS_ROW_ID,
    SystemSettings,
)


def excluded(connection: SlackConnection, channel_id: str | None) -> bool:
    return channel_id is not None and channel_id in (connection.excluded_channel_ids or [])


def allowed_chat() -> sa.ColumnElement[bool]:
    """Коррелированный фильтр: исключения действуют только для владельца/workspace."""
    blocked = sa.exists(
        sa.select(SlackConnection.user_id).where(
            SlackConnection.user_id == Chat.user_id,
            SlackConnection.team_id == Chat.slack_team_id,
            SlackConnection.excluded_channel_ids.contains(
                sa.func.jsonb_build_array(Chat.slack_channel_id)
            ),
        )
    )
    return ~blocked


async def direct_history_days(db: AsyncSession) -> int:
    days = await db.scalar(
        sa.select(SystemSettings.chat_direct_history_days).where(
            SystemSettings.id == SYSTEM_SETTINGS_ROW_ID
        )
    )
    return days or DEFAULT_CHAT_DIRECT_HISTORY_DAYS


async def direct_cutoff(db: AsyncSession) -> datetime:
    return datetime.now(UTC) - timedelta(days=await direct_history_days(db))


async def history_window(db: AsyncSession, chat: Chat) -> tuple[int | None, datetime | None]:
    """Окно API и его метаданные: только для личной Slack-переписки."""
    if not chat.slack_team_id or chat.slack_thread_ts:
        return None, None
    days = await direct_history_days(db)
    return days, datetime.now(UTC) - timedelta(days=days)


def visible_message(cutoff: datetime) -> sa.ColumnElement[bool]:
    """Локальные обсуждения тоже ограничены, иначе они возвращают старую историю."""
    return sa.or_(
        Chat.slack_team_id.is_(None),
        sa.and_(Chat.slack_thread_ts.is_not(None), Chat.slack_thread_ts != ""),
        ChatMessage.created_at >= cutoff,
    )


async def message_allowed(db: AsyncSession, chat: Chat, timestamp: datetime) -> bool:
    if chat.slack_team_id is None:
        return True
    connection = await db.get(SlackConnection, chat.user_id)
    if (
        connection
        and connection.team_id == chat.slack_team_id
        and excluded(connection, chat.slack_channel_id)
    ):
        return False
    return bool(chat.slack_thread_ts) or timestamp >= await direct_cutoff(db)


async def prepare_direct_session(db: AsyncSession, chat: Chat) -> None:
    """Resume сохраняется, пока использованная история не вышла за пределы N дней."""
    if not chat.slack_team_id or chat.slack_thread_ts:
        return
    days = await direct_history_days(db)
    now = datetime.now(UTC)
    if chat.session_history_days != days or (
        chat.session_history_expires_at is not None and chat.session_history_expires_at <= now
    ):
        chat.session_id = None
        chat.session_system_prompt = None
    cutoff = now - timedelta(days=days)
    if chat.context_started_at is not None:
        cutoff = max(cutoff, chat.context_started_at)
    oldest = await db.scalar(
        sa.select(sa.func.min(ChatMessage.created_at)).where(
            ChatMessage.chat_id == chat.id,
            ChatMessage.created_at >= cutoff,
        )
    )
    chat.session_history_days = days
    chat.session_history_expires_at = oldest + timedelta(days=days) if oldest is not None else None


def remember_direct_context(chat: Chat, messages: list[ChatMessage]) -> None:
    """
    Фиксирует срок именно переданной истории, включая поздний импорт между запросами.
    """
    if not chat.slack_team_id or chat.slack_thread_ts or not messages:
        return
    days = chat.session_history_days or DEFAULT_CHAT_DIRECT_HISTORY_DAYS
    expires = min(message.created_at for message in messages) + timedelta(days=days)
    if chat.session_history_expires_at is not None:
        expires = min(expires, chat.session_history_expires_at)
    chat.session_history_expires_at = expires
