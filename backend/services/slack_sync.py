"""
Повторное чтение привязанных обсуждений и восстановление пропущенных событий.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.slack import SlackClient, SlackError, open_slack_client
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.session import async_session_factory
from services import chat_history_policy
from services.slack_credentials import connection_token
from services.slack_errors import SlackReadIssue, object_unavailable
from services.slack_events import (
    MISSING_SLACK_CONTENT,
    DirectHistory,
    _id,
    _save_message,
    _timestamp,
    direct_history,
    process_event,
)
from services.slack_message_refs import SEARCH_DATE_OVERLAP, thread_root
from services.slack_metadata import refresh_chat_metadata
from services.slack_preferences import complete_backfill
from services.slack_reactions import save_reactions
from services.slack_read_state import mark_read as _mark_read
from services.slack_read_state import read_due as _read_due

logger = get_logger("slack_sync")
_SYNC_TIMEOUT_SECONDS = 600
_SYNC_STALE_SECONDS = 900
# Перекрытие защищает от задержки индексации поиска и разных часов.
_OVERLAP = timedelta(hours=1)
_BACKFILL_AFTER_DATE = "1970-01-01"


@dataclass
class SyncResult:
    processed: int = 0
    skipped: int = 0
    transient: int = 0
    issues: list[SlackReadIssue] = field(default_factory=list)

    @property
    def warning(self) -> str | None:
        if not self.skipped and not self.transient:
            return None
        summary = (
            f"Обработано обсуждений: {self.processed}; недоступно: {self.skipped}; "
            f"временных ошибок: {self.transient}"
        )
        details = list(dict.fromkeys(issue.describe() for issue in self.issues))
        return "\n".join([summary, *details])


def _deferred_threads(connection: SlackConnection, channel: str) -> set[str]:
    return {
        entry["thread_ts"]
        for entry in (connection.unavailable_reads or {}).values()
        if entry["channel_id"] == channel
        and entry["thread_ts"]
        and not _read_due(connection, channel, entry["thread_ts"])
    }


def _record_threads(connection: SlackConnection, channel: str, history: DirectHistory) -> None:
    # Успешная повторная проверка удаляет только соответствующую запись.
    for issue in history.issues:
        _mark_read(connection, issue.channel_id, issue.thread_ts, issue.code)
    for thread in history.read_threads:
        _mark_read(connection, channel, thread, None)


@asynccontextmanager
async def _sync_item(
    db: AsyncSession,
    result: SyncResult,
    connection: SlackConnection,
    channel: str,
    *,
    thread_ts: str | None = None,
) -> AsyncIterator[None]:
    try:
        async with db.begin_nested():
            yield
    except SlackError as exc:
        # Откат savepoint мог инвалидировать изменённый снимок подключения.
        await db.refresh(connection)
        if object_unavailable(exc):
            result.skipped += 1
            _mark_read(connection, channel, thread_ts, exc.slack_code or "unknown_error")
        elif exc.is_transient:
            result.transient += 1
        else:
            raise
        result.issues.append(SlackReadIssue(channel, exc.slack_code, thread_ts))
        logger.warning(
            "slack_sync_item_failed",
            user_id=str(connection.user_id),
            channel_id=channel,
            slack_code=exc.slack_code,
            decision="retry" if exc.is_transient else "skip",
        )
    else:
        result.processed += 1
        _mark_read(connection, channel, thread_ts, None)
    await db.commit()


async def _reconcile_missing(
    db: AsyncSession,
    client: SlackClient,
    chat: Chat,
    messages: list[dict[str, Any]],
    *,
    cutoff: datetime,
) -> bool:
    """Ограниченная выдача/поиск ЛС не доказывают отсутствие отдельного сообщения."""
    visible = {item["ts"] for item in messages if _timestamp(item.get("ts")) is not None}
    stored = list(
        (
            await db.scalars(
                sa.select(ChatMessage).where(
                    ChatMessage.chat_id == chat.id,
                    ChatMessage.slack_ts.is_not(None),
                    ChatMessage.deleted.is_(False),
                    *([ChatMessage.created_at >= cutoff] if not chat.slack_thread_ts else []),
                )
            )
        ).all()
    )
    changed = False
    for message in stored:
        if message.slack_ts in visible:
            continue
        if not chat.slack_thread_ts:
            assert chat.slack_channel_id is not None and message.slack_ts is not None
            try:
                snapshot = await client.message_snapshot(
                    channel=chat.slack_channel_id, timestamp=message.slack_ts
                )
            except SlackError as exc:
                if exc.slack_code != "message_not_found":
                    raise
            else:
                if isinstance(snapshot.get("text"), str):
                    changed = (
                        await _save_message(
                            db=db,
                            client=client,
                            chat=chat,
                            item={"user": message.author, **snapshot},
                            include_reactions=True,
                            preserve_missing_files=True,
                        )
                        or changed
                    )
                    continue
                changed = (
                    await save_reactions(
                        db,
                        chat_id=chat.id,
                        timestamp=message.slack_ts,
                        reactions=snapshot.get("reactions"),
                    )
                    or changed
                )
                continue
        message.content = MISSING_SLACK_CONTENT
        message.slack_blocks = []
        message.deleted = True
        message.reactions = []
        changed = True
    return changed


def _search_event(message: dict[str, Any]) -> dict[str, Any] | None:
    search_channel = message.get("channel")
    if not isinstance(search_channel, dict):
        return None
    channel = _id(search_channel.get("id"))
    if channel is None or _timestamp(message.get("ts")) is None:
        return None
    thread = thread_root(message)
    if _timestamp(thread) is not None:
        message = {**message, "thread_ts": thread}
    channel_type = (
        "mpim"
        if search_channel.get("is_mpim")
        else "im"
        if search_channel.get("is_im")
        else "channel"
    )
    return {**message, "type": "message", "channel": channel, "channel_type": channel_type}


async def _sync_backfills(
    db: AsyncSession,
    client: SlackClient,
    connection: SlackConnection,
    result: SyncResult,
    *,
    synced_direct: set[str],
) -> None:
    """Восстанавливает снятые исключения; один недоступный тред не блокирует остальные."""
    for backfill_channel, token in list((connection.channel_backfill or {}).items()):
        if chat_history_policy.excluded(connection, backfill_channel) or not _read_due(
            connection, backfill_channel
        ):
            continue
        if backfill_channel.startswith("D"):
            if backfill_channel in synced_direct:
                await complete_backfill(
                    db, connection=connection, channel=backfill_channel, token=token
                )
                await db.commit()
            continue
        known_issues = [
            entry
            for entry in (connection.unavailable_reads or {}).values()
            if entry["channel_id"] == backfill_channel
        ]
        if known_issues and not any(
            _read_due(connection, backfill_channel, entry["thread_ts"] or None)
            for entry in known_issues
        ):
            continue
        backfill_matches: list[dict[str, Any]] | None = None
        async with _sync_item(db, result, connection, backfill_channel):
            backfill_matches = await client.search_conversation(
                backfill_channel,
                after_date=_BACKFILL_AFTER_DATE,
                mention_user_id=connection.slack_user_id,
            )
        if backfill_matches is None:
            continue
        errors_before = result.skipped + result.transient
        deferred = False
        for message in backfill_matches:
            event = _search_event(message)
            if event is None or event["channel"] != backfill_channel:
                continue
            root = event.get("thread_ts") or event["ts"]
            if not _read_due(connection, backfill_channel, root):
                deferred = True
                continue
            async with _sync_item(db, result, connection, backfill_channel, thread_ts=root):
                await process_event(
                    db=db,
                    client=client,
                    connection=connection,
                    payload={"event": event},
                    from_history=True,
                )
        if not deferred and result.skipped + result.transient == errors_before:
            await complete_backfill(
                db, connection=connection, channel=backfill_channel, token=token
            )
            await db.commit()


async def _sync_contents(
    db: AsyncSession, client: SlackClient, connection: SlackConnection, since: datetime
) -> SyncResult:
    result = SyncResult()
    history_cutoff = await chat_history_policy.direct_cutoff(db)
    synced_direct: set[str] = set()
    oldest = max(0, (since - _OVERLAP).timestamp())
    direct_channels = await client.direct_conversations()
    listed = {item.get("id") for item in direct_channels}
    direct_channels.extend(
        {"id": channel, "is_im": True}
        for channel in (connection.channel_backfill or {})
        if channel.startswith("D") and channel not in listed
    )
    for channel in direct_channels:
        channel_id = _id(channel.get("id"))
        if channel_id is None or chat_history_policy.excluded(connection, channel_id):
            continue
        if not _read_due(connection, channel_id):
            continue
        channel_type = "mpim" if channel.get("is_mpim") else "im"
        async with _sync_item(db, result, connection, channel_id):
            history = await direct_history(
                client,
                channel_id,
                oldest=f"{history_cutoff.timestamp():.6f}",
                include_older_threads=True,
                deferred_threads=_deferred_threads(connection, channel_id),
            )
            result.skipped += history.skipped_threads
            result.issues.extend(history.issues)
            _record_threads(connection, channel_id, history)
            for message in sorted(history, key=lambda row: str(row.get("ts", ""))):
                history_event = {
                    **message,
                    "type": "message",
                    "channel": channel_id,
                    "channel_type": channel_type,
                }
                await process_event(
                    db=db,
                    client=client,
                    connection=connection,
                    payload={"event": history_event},
                    from_history=True,
                    include_reactions=True,
                )
            chat = await db.scalar(
                sa.select(Chat)
                .where(
                    Chat.user_id == connection.user_id,
                    Chat.slack_team_id == connection.team_id,
                    Chat.slack_channel_id == channel_id,
                    Chat.slack_thread_ts == "",
                )
                .with_for_update()
            )
            if chat is not None and await _reconcile_missing(
                db, client, chat, history, cutoff=history_cutoff
            ):
                chat.updated_at = datetime.now(UTC)
            synced_direct.add(channel_id)
    await _sync_backfills(db, client, connection, result, synced_direct=synced_direct)
    search_from = (since - _OVERLAP - SEARCH_DATE_OVERLAP).date().isoformat()
    for message in await client.search_mentions(connection.slack_user_id, after_date=search_from):
        ts = _timestamp(message.get("ts"))
        if ts is None or float(ts) < oldest:
            continue
        event = _search_event(message)
        if event is None:
            continue
        channel_id = event["channel"]
        if chat_history_policy.excluded(connection, channel_id) or not _read_due(
            connection, channel_id
        ):
            continue
        async with _sync_item(db, result, connection, channel_id):
            await process_event(
                db=db,
                client=client,
                connection=connection,
                payload={"event": event},
                from_history=True,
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
        if chat is None or chat_history_policy.excluded(connection, chat.slack_channel_id):
            continue
        assert chat.slack_channel_id is not None
        if not chat.slack_thread_ts and chat.slack_channel_id in synced_direct:
            continue
        if not _read_due(connection, chat.slack_channel_id, chat.slack_thread_ts or None):
            continue
        read_from = max(
            history_cutoff.timestamp(),
            chat.history_cleared_at.timestamp() if chat.history_cleared_at else 0,
        )
        async with _sync_item(
            db, result, connection, chat.slack_channel_id, thread_ts=chat.slack_thread_ts or None
        ):
            messages = (
                await client.messages(chat.slack_channel_id, thread_ts=chat.slack_thread_ts)
                if chat.slack_thread_ts
                else await direct_history(
                    client,
                    chat.slack_channel_id,
                    include_older_threads=True,
                    deferred_threads=_deferred_threads(connection, chat.slack_channel_id),
                    oldest=f"{read_from:.6f}",
                )
            )
            skipped_threads = messages.skipped_threads if isinstance(messages, DirectHistory) else 0
            incomplete = skipped_threads > 0 or bool(
                isinstance(messages, DirectHistory) and messages.deferred_threads
            )
            result.skipped += skipped_threads
            if isinstance(messages, DirectHistory):
                result.issues.extend(messages.issues)
                _record_threads(connection, chat.slack_channel_id, messages)
            changed = False
            for item in sorted(messages, key=lambda row: str(row.get("ts", ""))):
                changed = (
                    await _save_message(
                        db=db, client=client, chat=chat, item=item, include_reactions=True
                    )
                    or changed
                )
            if not incomplete or not chat.slack_thread_ts:
                changed = (
                    await _reconcile_missing(db, client, chat, messages, cutoff=history_cutoff)
                    or changed
                )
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
