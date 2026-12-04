"""
Повторное чтение привязанных обсуждений и восстановление пропущенных событий.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.slack import SlackClient, SlackError, open_slack_client
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.session import async_session_factory
from services.slack_credentials import connection_token
from services.slack_errors import object_unavailable
from services.slack_events import (
    MISSING_SLACK_CONTENT,
    DirectHistory,
    _id,
    _save_message,
    _timestamp,
    direct_history,
    process_event,
)
from services.slack_metadata import refresh_chat_metadata

logger = get_logger("slack_sync")
_SYNC_TIMEOUT_SECONDS = 600
_SYNC_STALE_SECONDS = 900
# Перекрытие защищает от задержки индексации поиска и разных часов.
_OVERLAP = timedelta(hours=1)


@dataclass
class SyncResult:
    processed: int = 0
    skipped: int = 0
    transient: int = 0

    @property
    def warning(self) -> str | None:
        if not self.skipped and not self.transient:
            return None
        return (
            f"Обработано обсуждений: {self.processed}; недоступно: {self.skipped}; "
            f"временных ошибок: {self.transient}"
        )


@asynccontextmanager
async def _sync_item(
    db: AsyncSession, result: SyncResult, connection: SlackConnection, channel: str
) -> AsyncIterator[None]:
    try:
        async with db.begin_nested():
            yield
    except SlackError as exc:
        if object_unavailable(exc):
            result.skipped += 1
        elif exc.is_transient:
            result.transient += 1
        else:
            raise
        logger.warning(
            "slack_sync_item_failed",
            user_id=str(connection.user_id),
            channel_id=channel,
            slack_code=exc.slack_code,
            decision="retry" if exc.is_transient else "skip",
        )
    else:
        result.processed += 1
    await db.commit()


async def _sync_contents(
    db: AsyncSession, client: SlackClient, connection: SlackConnection, since: datetime
) -> SyncResult:
    result = SyncResult()
    oldest = max(0, (since - _OVERLAP).timestamp())
    for channel in await client.direct_conversations():
        channel_id = _id(channel.get("id"))
        if channel_id is None:
            continue
        channel_type = "mpim" if channel.get("is_mpim") else "im"
        async with _sync_item(db, result, connection, channel_id):
            history = await direct_history(client, channel_id, oldest=f"{oldest:.6f}")
            result.skipped += history.skipped_threads
            for message in sorted(history, key=lambda row: str(row.get("ts", ""))):
                event = {
                    **message,
                    "type": "message",
                    "channel": channel_id,
                    "channel_type": channel_type,
                }
                await process_event(
                    db, client, connection=connection, payload={"event": event}, from_history=True
                )
    search_from = (since - _OVERLAP - timedelta(days=1)).date().isoformat()
    for message in await client.search_mentions(connection.slack_user_id, after_date=search_from):
        ts = _timestamp(message.get("ts"))
        if ts is None or float(ts) < oldest:
            continue
        search_channel = message.get("channel")
        if not isinstance(search_channel, dict):
            continue
        channel_id = _id(search_channel.get("id"))
        if channel_id is None:
            continue
        permalink = message.get("permalink")
        if isinstance(permalink, str):
            # Search API не возвращает thread_ts отдельным полем для ответа;
            # Slack включает его в query permalink.
            thread = parse_qs(urlsplit(permalink).query).get("thread_ts", [None])[0]
            if _timestamp(thread) is not None:
                message = {**message, "thread_ts": thread}
        channel_type = (
            "mpim"
            if search_channel.get("is_mpim")
            else "im"
            if search_channel.get("is_im")
            else "channel"
        )
        event = {**message, "type": "message", "channel": channel_id, "channel_type": channel_type}
        async with _sync_item(db, result, connection, channel_id):
            await process_event(
                db, client, connection=connection, payload={"event": event}, from_history=True
            )
    # Повторное чтение уже привязанных тредов также подхватывает пропущенные правки.
    bound = list(
        (
            await db.scalars(
                sa.select(Chat.id).where(
                    Chat.user_id == connection.user_id,
                    Chat.slack_team_id == connection.team_id,
                    Chat.slack_channel_id.is_not(None),
                    Chat.slack_thread_ts.is_not(None),
                )
            )
        ).all()
    )
    for chat_id in bound:
        chat = await db.scalar(
            sa.select(Chat).where(Chat.id == chat_id).with_for_update(skip_locked=True)
        )
        if chat is None:
            continue
        assert chat.slack_channel_id is not None
        async with _sync_item(db, result, connection, chat.slack_channel_id):
            messages = (
                await client.messages(chat.slack_channel_id, thread_ts=chat.slack_thread_ts)
                if chat.slack_thread_ts
                else await direct_history(
                    client,
                    chat.slack_channel_id,
                    include_older_threads=True,
                    oldest=f"{chat.history_cleared_at.timestamp():.6f}"
                    if chat.history_cleared_at
                    else None,
                )
            )
            skipped_threads = messages.skipped_threads if isinstance(messages, DirectHistory) else 0
            incomplete = skipped_threads > 0
            result.skipped += skipped_threads
            changed = False
            for item in sorted(messages, key=lambda row: str(row.get("ts", ""))):
                changed = (
                    await _save_message(db, client, chat, item, include_reactions=True) or changed
                )
            # При потере события удаления повторное чтение полного обсуждения
            # выявляет сообщения, которых Slack больше не возвращает. Не называем
            # причиной удаление: история может быть недоступна из-за её хранения.
            visible = {item["ts"] for item in messages if _timestamp(item.get("ts")) is not None}
            stored = list(
                (
                    await db.scalars(
                        sa.select(ChatMessage).where(
                            ChatMessage.chat_id == chat.id,
                            ChatMessage.slack_ts.is_not(None),
                            ChatMessage.deleted.is_(False),
                        )
                    )
                ).all()
            )
            for stored_message in stored:
                if not incomplete and stored_message.slack_ts not in visible:
                    stored_message.content = MISSING_SLACK_CONTENT
                    stored_message.deleted = True
                    stored_message.reactions = []
                    changed = True
            if changed:
                chat.updated_at = datetime.now(UTC)

    return result


async def sync_connection(user_id: uuid.UUID) -> None:
    """
    Защищает проход от параллельной доставки и сохраняет курсор только после успеха.
    """
    started = datetime.now(UTC)
    async with async_session_factory() as db:
        connection = await db.scalar(
            sa.update(SlackConnection)
            .where(
                SlackConnection.user_id == user_id,
                sa.or_(
                    SlackConnection.sync_started_at.is_(None),
                    SlackConnection.sync_started_at
                    < started - timedelta(seconds=_SYNC_STALE_SECONDS),
                ),
            )
            .values(sync_started_at=started, sync_error=None)
            .returning(SlackConnection)
        )
        await db.commit()
        if connection is None:
            return
        team_id, slack_user_id, since = (
            connection.team_id,
            connection.slack_user_id,
            connection.last_sync_at,
        )
    try:
        token = connection_token(connection)
        if not token:
            raise RuntimeError("Токен Slack не настроен")
        async with asyncio.timeout(_SYNC_TIMEOUT_SECONDS), open_slack_client(token) as client:
            identity = await client.identity()
            if identity.team_id != team_id or identity.user_id != slack_user_id:
                raise RuntimeError("Токен Slack не соответствует подключённому пользователю")
            async with async_session_factory() as db:
                connection = await db.get(SlackConnection, user_id)
                if (
                    connection is None
                    or connection.team_id != team_id
                    or connection.slack_user_id != slack_user_id
                ):
                    return
                result = await _sync_contents(db, client, connection, since)
                await refresh_chat_metadata(db, client, connection=connection)
                await db.commit()
        async with async_session_factory() as db:
            await db.execute(
                sa.update(SlackConnection)
                .where(
                    SlackConnection.user_id == user_id,
                    SlackConnection.sync_started_at == started,
                )
                .values(
                    last_sync_at=since if result.transient else started,
                    sync_started_at=None,
                    sync_error=None,
                    sync_warning=result.warning,
                )
            )
            await db.commit()
        logger.info(
            "slack_sync_completed",
            user_id=str(user_id),
            processed=result.processed,
            skipped=result.skipped,
            transient=result.transient,
            cursor_advanced=not result.transient,
            duration_seconds=(datetime.now(UTC) - started).total_seconds(),
        )
    except Exception as exc:
        logger.error(
            "slack_sync_failed",
            user_id=str(user_id),
            error_type=type(exc).__name__,
            slack_code=exc.slack_code if isinstance(exc, SlackError) else None,
        )
        async with async_session_factory() as db:
            await db.execute(
                sa.update(SlackConnection)
                .where(
                    SlackConnection.user_id == user_id,
                    SlackConnection.sync_started_at == started,
                )
                .values(sync_started_at=None, sync_error=str(exc)[:500])
            )
            await db.commit()
        raise
