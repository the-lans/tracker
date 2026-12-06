"""Обработка сохранённых событий Slack и восстановление очереди."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app_logging.config import get_logger
from clients.slack import SlackError, open_slack_client
from db.models.chats import SlackConnection, SlackEvent
from db.session import async_session_factory
from services.slack_credentials import connection_token
from services.slack_emoji import refresh_emoji_catalog
from services.slack_errors import CONNECTION_ERRORS, object_unavailable
from services.slack_event_queue import (
    EVENT_BATCH_SIZE,
    MAX_EVENT_ATTEMPTS,
    RETRY_DELAYS_SECONDS,
    SlackEventStatus,
    retry_delay,
)
from services.slack_events import process_event
from services.slack_metadata import refresh_chat_metadata
from services.slack_sync import sync_connection
from tasks.async_runner import run_with_fresh_pool
from tasks.celery_app import celery_app

logger = get_logger("slack_events")
_STALE_SECONDS = 900


@celery_app.task(name="process_slack_event")  # type: ignore[untyped-decorator]
def process_slack_event(event_id: str) -> None:
    run_with_fresh_pool(_process(event_id))


@celery_app.task(name="sync_slack_connection")  # type: ignore[untyped-decorator]
def sync_slack_connection(user_id: str) -> None:
    run_with_fresh_pool(sync_connection(uuid.UUID(user_id)))


async def _process(event_id: str) -> None:
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        claimed = await db.scalar(
            sa.update(SlackEvent)
            .where(
                SlackEvent.event_id == event_id,
                SlackEvent.status == SlackEventStatus.QUEUED,
                SlackEvent.attempts < MAX_EVENT_ATTEMPTS,
                sa.or_(SlackEvent.next_retry_at.is_(None), SlackEvent.next_retry_at <= now),
            )
            .values(
                status=SlackEventStatus.PROCESSING,
                processing_at=now,
                attempts=SlackEvent.attempts + 1,
                error=None,
                next_retry_at=None,
            )
            .returning(SlackEvent.event_id)
        )
        await db.commit()
    if claimed is None:
        return
    try:
        async with async_session_factory() as db:
            event = await db.get(SlackEvent, event_id)
            if event is None:
                return
            connection = await db.scalar(
                sa.select(SlackConnection).where(
                    SlackConnection.team_id == event.team_id,
                    SlackConnection.user_id == event.user_id
                    if event.user_id is not None
                    else SlackConnection.token_encrypted.is_(None),
                )
            )
            token = connection_token(connection) if connection is not None else ""
            if connection is not None:
                if not token:
                    raise SlackError("not_authed")
                async with open_slack_client(token) as client:
                    identity = await client.identity()
                    if (
                        identity.team_id != connection.team_id
                        or identity.user_id != connection.slack_user_id
                    ):
                        raise SlackError("invalid_auth")
                    incoming = event.payload.get("event")
                    allowed = True
                    if connection.token_encrypted and isinstance(incoming, dict):
                        channel = incoming.get("channel")
                        if isinstance(channel, str):
                            if channel.startswith("D") or incoming.get("channel_type") in (
                                "im",
                                "mpim",
                            ):
                                # Общий секрет приложения не открывает чужие ЛС.
                                direct = await client.direct_conversations()
                                allowed = any(item.get("id") == channel for item in direct)
                            else:
                                # Доступ мог быть отозван после создания локального чата.
                                await client.call(
                                    "conversations.history", {"channel": channel, "limit": 1}
                                )
                    if allowed:
                        if isinstance(incoming, dict) and incoming.get("type") == "emoji_changed":
                            await refresh_emoji_catalog(
                                db, client, connection=connection, force=True
                            )
                        await process_event(
                            db=db, client=client, connection=connection, payload=event.payload
                        )
                        channel_id = incoming.get("channel") if isinstance(incoming, dict) else None
                        if isinstance(channel_id, str):
                            await refresh_chat_metadata(
                                db, client, connection=connection, channel_id=channel_id
                            )
            # Восстановление могло передать событие другому воркеру, пока
            # этот исполнитель ожидал Slack. Завершать можно только свою попытку.
            await db.execute(
                sa.update(SlackEvent)
                .where(
                    SlackEvent.event_id == event_id,
                    SlackEvent.status == SlackEventStatus.PROCESSING,
                    SlackEvent.processing_at == now,
                )
                .values(status=SlackEventStatus.DONE, processing_at=None)
            )
            await db.commit()
    except Exception as exc:
        # Любая ошибка обработки должна попасть в долговечное состояние повтора.
        if not await _record_failure(event_id, started_at=now, exc=exc):
            raise


async def _record_failure(event_id: str, *, started_at: datetime, exc: Exception) -> bool:
    async with async_session_factory() as db:
        event = await db.get(SlackEvent, event_id)
        if event is None:
            return False
        skipped = isinstance(exc, SlackError) and object_unavailable(exc)
        permanent = isinstance(exc, SlackError) and exc.slack_code in CONNECTION_ERRORS
        failed = permanent or event.attempts >= MAX_EVENT_ATTEMPTS
        status = (
            SlackEventStatus.DONE
            if skipped
            else SlackEventStatus.FAILED
            if failed
            else SlackEventStatus.QUEUED
        )
        delay = retry_delay(
            event.attempts, retry_after=exc.retry_after if isinstance(exc, SlackError) else None
        )
        error = exc.slack_code if isinstance(exc, SlackError) else type(exc).__name__
        updated = await db.scalar(
            sa.update(SlackEvent)
            .where(
                SlackEvent.event_id == event_id,
                SlackEvent.status == SlackEventStatus.PROCESSING,
                SlackEvent.processing_at == started_at,
            )
            .values(
                status=status,
                processing_at=None,
                error=error,
                next_retry_at=datetime.now(UTC) + timedelta(seconds=delay)
                if status == SlackEventStatus.QUEUED
                else None,
            )
            .returning(SlackEvent.event_id)
        )
        await db.commit()
        if updated is not None:
            logger.warning(
                "slack_event_processing_failed",
                event_id=event_id,
                error_type=type(exc).__name__,
                slack_code=error,
                attempt=event.attempts,
                decision=status,
            )
    return skipped


async def recover_slack_events() -> None:
    now = datetime.now(UTC)
    threshold = now - timedelta(seconds=_STALE_SECONDS)
    async with async_session_factory() as db:
        await db.execute(
            sa.update(SlackEvent)
            .where(
                SlackEvent.status == SlackEventStatus.PROCESSING,
                SlackEvent.processing_at < threshold,
            )
            .values(
                status=sa.case(
                    (SlackEvent.attempts >= MAX_EVENT_ATTEMPTS, SlackEventStatus.FAILED),
                    else_=SlackEventStatus.QUEUED,
                ),
                processing_at=None,
                next_retry_at=now + timedelta(seconds=RETRY_DELAYS_SECONDS[0]),
                error="Обработка потеряла воркер",
            )
        )
        await db.execute(
            sa.update(SlackEvent)
            .where(
                SlackEvent.status == SlackEventStatus.QUEUED,
                SlackEvent.attempts >= MAX_EVENT_ATTEMPTS,
            )
            .values(status=SlackEventStatus.FAILED, next_retry_at=None)
        )
        pending = (
            await db.scalars(
                sa.select(SlackEvent.event_id)
                .where(
                    SlackEvent.status == SlackEventStatus.QUEUED,
                    SlackEvent.attempts < MAX_EVENT_ATTEMPTS,
                    sa.or_(SlackEvent.next_retry_at.is_(None), SlackEvent.next_retry_at <= now),
                )
                .order_by(SlackEvent.created_at)
                .limit(EVENT_BATCH_SIZE)
            )
        ).all()
        connections = (
            await db.scalars(
                sa.select(SlackConnection.user_id).where(
                    SlackConnection.last_sync_at < threshold,
                    sa.or_(
                        SlackConnection.sync_started_at.is_(None),
                        SlackConnection.sync_started_at < threshold,
                    ),
                )
            )
        ).all()
        await db.commit()
    for event_id in pending:
        process_slack_event.delay(event_id)
    for user_id in connections:
        sync_slack_connection.delay(str(user_id))
