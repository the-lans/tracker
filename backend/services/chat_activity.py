"""Активность чатов использует общий бюджет и очередь событий задач."""

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.activity import AgentActivityUsage
from db.models.chat_activity import ChatActivityEvent, ChatActivityJournal
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.enums import EnvVariableScope
from db.models.env_vars import EnvVariable
from db.session import async_session_factory
from services.activity_stream import (
    DATABASE_TIMEOUT_SECONDS,
    QUEUE_LIMIT,
    SENSITIVE,
    ActivityPublisher,
)
from services.agent_activity import (
    CLEANUP_BATCH,
    DETAIL_BUDGET_DENOMINATOR,
    DETAIL_BUDGET_NUMERATOR,
    PAGE_SIZE,
    _fresh_events,
    _prune,
    budget_bytes,
    payload_size,
    usage_lock,
)
from services.crypto import decrypt
from services.slack_credentials import connection_secret, connection_token

logger = get_logger("chat_activity")


async def activity_secrets(db: AsyncSession, user_id: uuid.UUID) -> tuple[str, ...]:
    values = list(
        await db.scalars(
            sa.select(EnvVariable.value_encrypted).where(
                EnvVariable.scope == EnvVariableScope.GLOBAL,
                EnvVariable.is_secret.is_(True),
            )
        )
    )
    secrets = [decrypt(value) for value in values]
    connection = await db.get(SlackConnection, user_id)
    if connection:
        secrets.extend((connection_token(connection), connection_secret(connection)))
    return tuple(value for value in secrets if value)


async def prune_chat_activity(db: AsyncSession, usage: AgentActivityUsage, target: int) -> int:
    if usage.payload_bytes <= target:
        return 0
    rows = await db.scalars(
        sa.select(ChatActivityJournal)
        .join(Chat)
        .where(
            ChatActivityJournal.payload_bytes > 0,
            sa.or_(
                Chat.generation_id.is_distinct_from(ChatActivityJournal.generation_id),
                Chat.generation_status.not_in(("running", "queued", "awaiting_limit", "stopping")),
            ),
        )
        .order_by(ChatActivityJournal.created_at, ChatActivityJournal.generation_id)
        .limit(CLEANUP_BATCH)
    )
    count = 0
    for journal in rows:
        if usage.payload_bytes <= target:
            break
        await db.execute(
            sa.delete(ChatActivityEvent).where(
                ChatActivityEvent.generation_id == journal.generation_id
            )
        )
        usage.payload_bytes -= journal.payload_bytes
        journal.payload_bytes = 0
        journal.deleted = True
        count += 1
    return count


async def append_chat_activity(
    db: AsyncSession, *, chat_id: uuid.UUID, generation_id: uuid.UUID, event: dict[str, Any]
) -> None:
    usage = await usage_lock(db)
    chat = await db.get(Chat, chat_id)
    if (
        chat is None
        or chat.generation_id != generation_id
        or chat.generation_status not in ("running", "stopping")
    ):
        return
    journal = await db.get(ChatActivityJournal, generation_id)
    if journal is None:
        journal = ChatActivityJournal(
            generation_id=generation_id,
            chat_id=chat_id,
            processed_events=0,
            last_sequence=0,
            payload_bytes=0,
            deleted=False,
            truncated=False,
        )
        db.add(journal)
        await db.flush()
    if journal.deleted:
        return
    journal.processed_events += 1
    key = f"{event['kind']}:{event['event_id']}"
    exists = await db.scalar(
        sa.select(ChatActivityEvent.sequence).where(
            ChatActivityEvent.generation_id == generation_id, ChatActivityEvent.event_key == key
        )
    )
    if not _fresh_events([event], {key} if exists is not None else set()):
        await db.commit()
        return
    budget = await budget_bytes(db)
    payload = dict(event)
    payload.setdefault("timestamp", datetime.now(UTC).isoformat())
    size = payload_size(payload)
    await _prune(db, usage, max(0, budget - size))
    if usage.payload_bytes + size > budget * DETAIL_BUDGET_NUMERATOR // DETAIL_BUDGET_DENOMINATOR:
        payload.pop("details", None)
        journal.truncated = True
        if payload.get("kind") in {"text", "thinking"}:
            await db.commit()
            return
        size = payload_size(payload)
    if usage.payload_bytes + size > budget:
        journal.truncated = True
    else:
        journal.last_sequence += 1
        journal.truncated = journal.truncated or bool(payload.get("details_truncated"))
        db.add(
            ChatActivityEvent(
                generation_id=generation_id,
                sequence=journal.last_sequence,
                event_key=key,
                payload=payload,
                payload_bytes=size,
            )
        )
        journal.payload_bytes += size
        usage.payload_bytes += size
    await db.commit()


async def finish_chat_activity(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    generation_id: uuid.UUID,
    expected: int,
    incomplete: bool,
) -> None:
    if not await db.scalar(sa.select(Chat.id).where(Chat.id == chat_id)):
        return
    statement = insert(ChatActivityJournal).values(
        generation_id=generation_id,
        chat_id=chat_id,
        processed_events=0,
        last_sequence=0,
        payload_bytes=0,
        deleted=False,
        truncated=incomplete or expected > 0,
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[ChatActivityJournal.generation_id],
            set_={
                "truncated": sa.or_(
                    ChatActivityJournal.truncated,
                    sa.literal(incomplete),
                    ChatActivityJournal.processed_events < expected,
                )
            },
        )
    )
    await db.commit()


async def read_chat_activity(
    db: AsyncSession, *, chat: Chat, generation_id: uuid.UUID, after: int
) -> dict[str, Any]:
    journal = await db.get(ChatActivityJournal, generation_id)
    if journal is not None and journal.chat_id != chat.id:
        journal = None
    rows = list(
        await db.scalars(
            sa.select(ChatActivityEvent)
            .where(
                ChatActivityEvent.generation_id == generation_id,
                ChatActivityEvent.sequence > after,
                sa.exists(
                    sa.select(ChatActivityJournal.generation_id).where(
                        ChatActivityJournal.generation_id == generation_id,
                        ChatActivityJournal.chat_id == chat.id,
                    )
                ),
            )
            .order_by(ChatActivityEvent.sequence)
            .limit(PAGE_SIZE + 1)
        )
    )
    page = rows[:PAGE_SIZE]
    active = chat.generation_id == generation_id and chat.generation_status in (
        "running",
        "queued",
        "awaiting_limit",
        "stopping",
    )
    status = chat.generation_status if chat.generation_id == generation_id else None
    if status is None:
        message = await db.get(ChatMessage, generation_id)
        status = message.local_status if message and message.chat_id == chat.id else "idle"
    return {
        "node_log_id": str(generation_id),
        "node_status": (
            "running"
            if active
            else "stopped"
            if status == "stopped"
            else "failed"
            if status == "failed"
            else "success"
        ),
        "state": "absent" if journal is None else "deleted" if journal.deleted else "available",
        "truncated": bool(journal and journal.truncated),
        "last_sequence": journal.last_sequence if journal else 0,
        "next_after": page[-1].sequence if page else after,
        "has_more": len(rows) > PAGE_SIZE,
        "events": [{**dict(row.payload), "sequence": row.sequence} for row in page],
    }


class ChatActivityPublisher(ActivityPublisher):
    def __init__(
        self,
        redis: Redis,
        *,
        chat_id: uuid.UUID,
        generation_id: uuid.UUID,
        secrets: tuple[str, ...] = (),
    ) -> None:
        super().__init__(redis)
        self.chat_id = chat_id
        self.generation_id = generation_id
        self.secrets = tuple(
            sorted(
                {*secrets, *(v for k, v in os.environ.items() if SENSITIVE.search(k))} - {""},
                key=len,
                reverse=True,
            )
        )

    def _active_ids(self) -> tuple[uuid.UUID | None, uuid.UUID | None]:
        return self.generation_id, self.chat_id

    async def __call__(self, event: dict[str, Any]) -> None:
        if len(self._queue) >= QUEUE_LIMIT:
            self.incomplete = True
        await super().__call__(event)

    async def drain(self) -> None:
        await super().drain()
        expected = self.expected_events(self.generation_id)
        if expected is None:
            return
        try:
            async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), async_session_factory() as db:
                await finish_chat_activity(
                    db,
                    chat_id=self.chat_id,
                    generation_id=self.generation_id,
                    expected=expected,
                    incomplete=self.incomplete,
                )
        except Exception:
            logger.warning(
                "chat_activity_finalization_failed", generation_id=str(self.generation_id)
            )

    async def _write(self, node_id: uuid.UUID, task_id: uuid.UUID, event: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), async_session_factory() as db:
                if self.node_id != node_id:
                    chat = await db.get(Chat, task_id)
                    if chat is None:
                        return
                    configured_secrets = await activity_secrets(db, chat.user_id)
                    self.secrets = tuple(
                        sorted({*self.secrets, *configured_secrets}, key=len, reverse=True)
                    )
                    self.node_id = node_id
                await append_chat_activity(
                    db, chat_id=task_id, generation_id=node_id, event=self._prepare_payload(event)
                )
        except Exception:
            self.incomplete = True
            logger.warning("chat_activity_delivery_failed", generation_id=str(node_id))
