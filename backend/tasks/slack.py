"""Обработка сохранённых событий Slack и восстановление очереди."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app_logging.config import get_logger
from clients.slack import open_slack_client
from db.models.chats import SlackConnection, SlackEvent
from db.session import async_session_factory
from services.slack_events import process_event
from services.slack_sync import sync_connection
from tasks.async_runner import run_with_fresh_pool
from tasks.celery_app import celery_app

logger = get_logger("slack_events")
_STALE_SECONDS = 900


@celery_app.task(  # type: ignore[untyped-decorator]
    name="process_slack_event", autoretry_for=(Exception,), retry_backoff=True, max_retries=5
)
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
            .where(SlackEvent.event_id == event_id, SlackEvent.status == "queued")
            .values(
                status="processing", processing_at=now, attempts=SlackEvent.attempts + 1, error=None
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
                sa.select(SlackConnection).where(SlackConnection.team_id == event.team_id)
            )
            token = os.environ.get("SLACK_USER_TOKEN", "")
            if connection is not None:
                if not token:
                    raise RuntimeError("Не настроен пользовательский токен Slack")
                async with open_slack_client(token) as client:
                    identity = await client.identity()
                    if (
                        identity.team_id != connection.team_id
                        or identity.user_id != connection.slack_user_id
                    ):
                        raise RuntimeError("Токен Slack не соответствует подключённому аккаунту")
                    await process_event(db, client, connection=connection, payload=event.payload)
            # Восстановление могло передать событие другому воркеру, пока
            # этот исполнитель ожидал Slack. Завершать можно только свою попытку.
            await db.execute(
                sa.update(SlackEvent)
                .where(
                    SlackEvent.event_id == event_id,
                    SlackEvent.status == "processing",
                    SlackEvent.processing_at == now,
                )
                .values(status="done", processing_at=None)
            )
            await db.commit()
    except Exception as exc:
        logger.error(
            "slack_event_processing_failed", event_id=event_id, error_type=type(exc).__name__
        )
        async with async_session_factory() as db:
            await db.execute(
                sa.update(SlackEvent)
                .where(
                    SlackEvent.event_id == event_id,
                    SlackEvent.status == "processing",
                    SlackEvent.processing_at == now,
                )
                .values(status="queued", processing_at=None, error=type(exc).__name__)
            )
            await db.commit()
        raise


async def recover_slack_events() -> None:
    threshold = datetime.now(UTC) - timedelta(seconds=_STALE_SECONDS)
    async with async_session_factory() as db:
        await db.execute(
            sa.update(SlackEvent)
            .where(SlackEvent.status == "processing", SlackEvent.processing_at < threshold)
            .values(status="queued", processing_at=None, error="Обработка потеряла воркер")
        )
        pending = (
            await db.scalars(
                sa.select(SlackEvent.event_id)
                .where(SlackEvent.status == "queued")
                .order_by(SlackEvent.created_at)
                .limit(200)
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
