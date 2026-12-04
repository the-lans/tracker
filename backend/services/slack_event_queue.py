"""Статусы, интервалы и ручной повтор долговечной очереди Slack."""

import uuid
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import SlackConnection, SlackEvent
from services.errors import ValidationError

MAX_EVENT_ATTEMPTS = 6
EVENT_BATCH_SIZE = 200
RETRY_DELAYS_SECONDS = (30, 60, 120, 240, 480)


class SlackEventStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


def retry_delay(attempt: int, *, retry_after: int | None = None) -> int:
    index = min(max(attempt - 1, 0), len(RETRY_DELAYS_SECONDS) - 1)
    delay = RETRY_DELAYS_SECONDS[index]
    return max(delay, retry_after) if retry_after is not None else delay


async def failed_event_count(db: AsyncSession, *, user_id: uuid.UUID) -> int:
    count = await db.scalar(
        sa.select(sa.func.count())
        .select_from(SlackEvent)
        .where(
            SlackEvent.user_id == user_id,
            SlackEvent.status == SlackEventStatus.FAILED,
        )
    )
    return int(count or 0)


async def retry_failed_events(db: AsyncSession, *, user_id: uuid.UUID) -> None:
    connection = await db.get(SlackConnection, user_id)
    if connection is None:
        raise ValidationError("Подключение Slack недоступно")
    await db.execute(
        sa.update(SlackEvent)
        .where(
            SlackEvent.user_id == user_id,
            SlackEvent.team_id == connection.team_id,
            SlackEvent.status == SlackEventStatus.FAILED,
        )
        .values(
            status=SlackEventStatus.QUEUED,
            attempts=0,
            next_retry_at=None,
            processing_at=None,
            error=None,
        )
    )
    await db.commit()
