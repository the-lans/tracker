"""Работа с личными чатами."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.access import get_personal_or_404
from services.chat_files import freeze_attachments, snapshot_attachments
from services.chat_history_policy import allowed_chat, direct_cutoff, visible_message
from services.chat_titles import short_chat_title
from services.errors import ChatComposerConflictError, ConflictError, NotFoundError, ValidationError
from services.system_settings import get_system_settings
from services.tracker_day import day_bounds, day_of


async def unread_count(db: AsyncSession, *, user: User) -> int:
    count = await db.scalar(
        sa.select(sa.func.count())
        .select_from(Chat)
        .where(
            Chat.user_id == user.id,
            allowed_chat(),
            Chat.hidden.is_(False),
            Chat.unread_at.is_not(None),
            sa.or_(Chat.read_at.is_(None), Chat.unread_at > Chat.read_at),
        )
    )
    return count or 0


async def get_chat(db: AsyncSession, *, user: User, chat_id: uuid.UUID) -> Chat:
    chat = await get_personal_or_404(db, Chat, chat_id, user=user, not_found="Чат не найден")
    if not await db.scalar(sa.select(Chat.id).where(Chat.id == chat.id, allowed_chat())):
        raise NotFoundError("Чат исключён из подключения Slack")
    return chat


async def list_chats(
    db: AsyncSession, *, user: User, search: str, include_hidden: bool = False
) -> list[Chat]:
    query = sa.select(Chat).where(Chat.user_id == user.id, allowed_chat())
    if not include_hidden:
        query = query.where(Chat.hidden.is_(False))
    if search:
        message_match = sa.exists(
            sa.select(ChatMessage.id).where(
                ChatMessage.chat_id == Chat.id,
                visible_message(await direct_cutoff(db)),
                sa.or_(
                    ChatMessage.content.icontains(search, autoescape=True),
                    ChatMessage.local_prompt.icontains(search, autoescape=True),
                ),
            )
        )
        query = query.where(sa.or_(Chat.title.icontains(search, autoescape=True), message_match))
    latest = _latest_message_time(await direct_cutoff(db))
    return list(
        (
            await db.scalars(
                query.order_by(latest.desc().nulls_last(), Chat.created_at.desc(), Chat.id)
            )
        ).all()
    )


def _latest_message_time(cutoff: datetime) -> ScalarSelect[datetime]:
    return (
        sa.select(ChatMessage.created_at)
        .where(
            ChatMessage.chat_id == Chat.id,
            ChatMessage.deleted.is_(False),
            visible_message(cutoff),
        )
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(1)
        .correlate(Chat)
        .scalar_subquery()
    )


async def last_message_times(
    db: AsyncSession, items: list[Chat]
) -> dict[uuid.UUID, datetime | None]:
    """Время последнего доступного сообщения: один запрос для всего списка."""
    if not items:
        return {}
    latest = _latest_message_time(await direct_cutoff(db))
    rows = await db.execute(
        sa.select(Chat.id, latest).where(Chat.id.in_([chat.id for chat in items]))
    )
    return {chat_id: timestamp for chat_id, timestamp in rows}


async def set_visibility(db: AsyncSession, *, user: User, chat_id: uuid.UUID, hidden: bool) -> Chat:
    # Та же блокировка используется обработчиком Slack; последнее действие не теряется.
    chat = await db.scalar(
        sa.select(Chat)
        .where(
            Chat.id == chat_id,
            Chat.user_id == user.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.hidden != hidden:
        await db.execute(
            sa.update(Chat)
            .where(Chat.id == chat.id)
            .values(
                hidden=hidden,
                hidden_at=sa.func.clock_timestamp() if hidden else Chat.hidden_at,
                updated_at=Chat.updated_at,
            )
        )
    await db.commit()
    await db.refresh(chat)
    return chat


async def create_chat(db: AsyncSession, *, user: User, title: str) -> Chat:
    chat = Chat(id=uuid.uuid4(), user_id=user.id, title=short_chat_title(title), draft="")
    db.add(chat)
    await db.commit()
    await db.refresh(chat)
    return chat


async def _message_query(
    db: AsyncSession, chat: Chat, cutoff: datetime | None = None
) -> sa.Select[ChatMessage]:
    return (
        sa.select(ChatMessage)
        .join(Chat, Chat.id == ChatMessage.chat_id)
        .where(
            ChatMessage.chat_id == chat.id,
            allowed_chat(),
            visible_message(cutoff if cutoff is not None else await direct_cutoff(db)),
        )
    )


async def list_messages(db: AsyncSession, *, chat: Chat) -> list[ChatMessage]:
    query = (await _message_query(db, chat)).order_by(ChatMessage.received_at, ChatMessage.id)
    return list((await db.scalars(query)).all())


def message_cursor(message: ChatMessage) -> str:
    return f"{message.received_at.isoformat()}|{message.id}"


async def message_page(
    *,
    db: AsyncSession,
    chat: Chat,
    limit: int,
    before: str | None,
    after: str | None,
    cutoff: datetime | None = None,
) -> tuple[list[ChatMessage], bool]:
    if before and after:
        raise ValidationError("Укажите только одно направление загрузки сообщений")
    query = await _message_query(db, chat, cutoff)
    if cursor := before or after:
        try:
            raw_time, raw_id = cursor.split("|")
            at, identity = datetime.fromisoformat(raw_time), uuid.UUID(raw_id)
            if at.tzinfo is None or at.utcoffset() is None:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ValidationError("Некорректный курсор сообщений") from exc
        position = sa.tuple_(ChatMessage.received_at, ChatMessage.id)
        boundary = sa.tuple_(at, identity)
        # Включаем опорное сообщение при обновлении: оно может ещё формироваться.
        query = query.where(position >= boundary if after else position < boundary)
    if after:
        query = query.order_by(ChatMessage.received_at, ChatMessage.id)
    else:
        query = query.order_by(ChatMessage.received_at.desc(), ChatMessage.id.desc())
    rows = list((await db.scalars(query.limit(limit + 1))).all())
    more = len(rows) > limit
    rows = rows[:limit]
    return (rows if after else list(reversed(rows))), more


async def refresh_messages(
    *, db: AsyncSession, chat: Chat, identities: list[uuid.UUID], cutoff: datetime | None
) -> list[ChatMessage]:
    if not identities:
        return []
    query = (await _message_query(db, chat, cutoff)).where(ChatMessage.id.in_(identities))
    return list((await db.scalars(query)).all())


async def add_local_message(
    db: AsyncSession, *, chat: Chat, author: str, content: str
) -> ChatMessage:
    locked = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ConflictError("Чат больше не существует")
    if locked.slack_team_id is not None:
        raise ConflictError("История Slack-чата обновляется из Slack")
    message = ChatMessage(id=uuid.uuid4(), chat_id=locked.id, author=author, content=content)
    db.add(message)
    locked.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(message)
    return message


async def save_draft(
    *,
    db: AsyncSession,
    chat: Chat,
    draft: str | None = None,
    prompt: str | None = None,
    expected_draft: str | None = None,
    expected_prompt: str | None = None,
) -> Chat:
    locked = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ConflictError("Чат больше не существует")
    # Сравниваем оба поля до изменения: конфликт не должен частично записать второе.
    for value, expected, current in (
        (draft, expected_draft, locked.draft),
        (prompt, expected_prompt, locked.reply_prompt),
    ):
        if value is not None and expected is not None and current not in (expected, value):
            raise ChatComposerConflictError(
                "Текст на сервере изменён. Сравните варианты перед записью"
            )
    if draft is not None:
        if locked.delivery_status in ("sending", "unknown"):
            raise ConflictError("Сначала проверьте результат отправки")
        locked.draft = draft
    if prompt is not None:
        locked.reply_prompt = prompt
    await db.commit()
    await db.refresh(locked)
    return locked


async def send_draft(db: AsyncSession, *, user: User, chat: Chat) -> ChatMessage | None:
    # Блокировка не позволяет двум запросам отправить один черновик дважды.
    locked = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None or (not locked.draft.strip() and not locked.draft_attachments):
        return None
    if locked.generation_status in ("queued", "running", "awaiting_limit", "stopping"):
        raise ConflictError("Дождитесь завершения генерации ответа")
    message_id = uuid.uuid4()
    frozen_files = await freeze_attachments(chat.id, locked.draft_attachments)
    attachments = await snapshot_attachments(chat.id, message_id, frozen_files)
    message = ChatMessage(
        id=message_id,
        chat_id=chat.id,
        author=user.email,
        content=locked.draft,
        attachments=attachments,
    )
    db.add(message)
    locked.draft = ""
    locked.draft_attachments = []
    await db.commit()
    await db.refresh(message)
    return message


async def reset_context(db: AsyncSession, *, user: User, chat_id: uuid.UUID) -> Chat:
    """
    Начинает новый контекст с начала текущего дня «Дейли», сохраняя историю.
    """
    settings = await get_system_settings(db)
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.slack_team_id and chat.slack_thread_ts:
        raise ConflictError("Сброс контекста доступен только в личной переписке")
    if chat.generation_status in ("queued", "running", "awaiting_limit", "stopping"):
        raise ConflictError("Дождитесь завершения формирования ответа")
    if chat.delivery_status in ("sending", "unknown"):
        raise ConflictError("Сначала проверьте результат отправки")
    await db.execute(
        sa.update(Chat)
        .where(Chat.id == chat.id)
        .values(
            context_started_at=day_bounds(
                day_of(datetime.now(UTC), settings.day_start_time), settings.day_start_time
            )[0],
            session_id=None,
            session_system_prompt=None,
            llm_account_id=None,
            generation_id=None,
            generation_status="idle",
            generation_error=None,
            generation_prompt=None,
            generation_input_encrypted=None,
            generation_started_at=None,
            generation_next_attempt_at=None,
            repository_versions=[],
        )
    )
    await db.commit()
    await db.refresh(chat)
    return chat


def context_messages_query(
    chat: Chat, *, history_cutoff: datetime | None = None
) -> sa.Select[ChatMessage]:
    """
    История для модели; поздний импорт старых сообщений не возвращает старый контекст.
    """
    query = (
        sa.select(ChatMessage)
        .join(Chat, Chat.id == ChatMessage.chat_id)
        .where(ChatMessage.chat_id == chat.id, allowed_chat())
    )
    if history_cutoff is not None:
        query = query.where(visible_message(history_cutoff))
    if chat.context_started_at is not None:
        message_time = sa.case(
            (ChatMessage.slack_ts.is_not(None), ChatMessage.created_at),
            else_=ChatMessage.received_at,
        )
        query = query.where(message_time >= chat.context_started_at)
    return query.order_by(ChatMessage.received_at, ChatMessage.id)
