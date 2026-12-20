"""
Подтверждённая отправка ответа без автоматического повтора при неизвестном результате.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackError, SlackSendUncertain, open_slack_client
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services.chat_files import freeze_attachments, snapshot_attachments
from services.errors import ConflictError, ServiceUnavailableError, ValidationError
from services.slack_credentials import connection_token

_RESOLVE_AFTER_SECONDS = 90
_DELIVERY_TIMEOUT_SECONDS = 60


async def send_slack_draft(db: AsyncSession, *, user: User, chat_id: uuid.UUID) -> ChatMessage:
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None or not chat.slack_team_id or not chat.slack_channel_id:
        raise ValidationError("Чат не подключён к Slack")
    if chat.delivery_status in ("sending", "unknown"):
        raise ConflictError("Результат предыдущей отправки неизвестен. Проверьте сообщение в Slack")
    if chat.generation_status in ("queued", "running", "awaiting_limit", "stopping"):
        raise ConflictError("Дождитесь завершения генерации ответа")
    if not chat.draft.strip() and not chat.draft_attachments:
        raise ValidationError("Черновик пуст")
    connection = await db.get(SlackConnection, user.id)
    if connection is None or connection.team_id != chat.slack_team_id:
        raise ValidationError("Подключение Slack недоступно")
    token = connection_token(connection)
    if not token:
        raise ServiceUnavailableError("Токен Slack не настроен")
    channel, thread, content = chat.slack_channel_id, chat.slack_thread_ts or None, chat.draft
    selected = list(chat.draft_attachments or [])
    frozen_files = await freeze_attachments(chat_id, selected)
    team_id, slack_user_id = connection.team_id, connection.slack_user_id
    chat.delivery_status = "sending"
    chat.delivery_started_at = datetime.now(UTC)
    chat.delivery_text = content
    chat.delivery_attachments = selected
    chat.delivery_error = None
    await db.commit()
    try:
        async with asyncio.timeout(_DELIVERY_TIMEOUT_SECONDS), open_slack_client(token) as client:
            identity = await client.identity()
            if identity.team_id != team_id or identity.user_id != slack_user_id:
                raise ValidationError(
                    "Токен Slack больше не соответствует подключённому пользователю"
                )
            if frozen_files:
                sent = await client.send_files(
                    channel=channel, thread_ts=thread, text=content, files=frozen_files
                )
            else:
                sent = await client.send(channel=channel, thread_ts=thread, text=content)
    except (SlackSendUncertain, TimeoutError):
        await _mark_delivery(
            db, chat_id, "unknown", "Проверьте сообщение в Slack перед повторной отправкой"
        )
        raise ConflictError("Результат отправки неизвестен. Проверьте сообщение в Slack") from None
    except (SlackError, ValidationError) as exc:
        await _mark_delivery(db, chat_id, "failed", str(exc))
        raise
    # После сетевого вызова все сбои БД оставляют состояние sending: повтор запрещён.
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise ConflictError("Чат удалён после отправки в Slack")
    ts = sent["ts"]
    message_id = uuid.uuid4()
    attachments = await snapshot_attachments(chat_id, message_id, frozen_files)
    stmt = insert(ChatMessage).values(
        id=message_id,
        chat_id=chat_id,
        author=slack_user_id,
        content=content,
        slack_ts=ts,
        slack_revision=Decimal(ts),
        created_at=datetime.fromtimestamp(float(ts), tz=UTC),
        deleted=False,
        attachments=[
            {**attachment, "id": item["id"]}
            for attachment, item in zip(attachments, sent.get("files", []), strict=True)
        ],
    )
    await db.execute(stmt.on_conflict_do_nothing(constraint="uq_chat_messages_slack_ts"))
    if chat.draft == content:
        chat.draft = ""
    if chat.draft_attachments == selected:
        chat.draft_attachments = []
    chat.delivery_attachments = []
    chat.delivery_status = None
    chat.delivery_text = None
    chat.delivery_started_at = None
    chat.delivery_error = None
    await db.commit()
    message = await db.scalar(
        sa.select(ChatMessage).where(ChatMessage.chat_id == chat_id, ChatMessage.slack_ts == ts)
    )
    if message is None:
        raise ConflictError("Ответ отправлен, но не найден в истории")
    return message


async def _mark_delivery(db: AsyncSession, chat_id: uuid.UUID, status: str, error: str) -> None:
    await db.execute(
        sa.update(Chat)
        .where(Chat.id == chat_id, Chat.delivery_status == "sending")
        .values(delivery_status=status, delivery_error=error)
    )
    await db.commit()


async def resolve_delivery(
    db: AsyncSession, *, user: User, chat_id: uuid.UUID, was_sent: bool
) -> Chat:
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None or chat.delivery_status not in ("sending", "unknown"):
        raise ConflictError("Нет отправки с неизвестным результатом")
    if (
        chat.delivery_status == "sending"
        and chat.delivery_started_at
        and chat.delivery_started_at > datetime.now(UTC) - timedelta(seconds=_RESOLVE_AFTER_SECONDS)
    ):
        raise ConflictError("Отправка ещё выполняется; дождитесь результата")
    if was_sent and chat.draft_attachments == chat.delivery_attachments:
        chat.draft_attachments = []
    if was_sent and chat.draft == chat.delivery_text:
        chat.draft = ""
    chat.delivery_attachments = []
    chat.delivery_status = None
    chat.delivery_started_at = None
    chat.delivery_error = None
    chat.delivery_text = None
    await db.commit()
    await db.refresh(chat)
    return chat
