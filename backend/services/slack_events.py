"""Идемпотентная обработка полученных событий Slack."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.slack import SlackClient, SlackError
from db.models.chats import Chat, ChatMessage, ExpiredSlackThread, SlackConnection
from services import chat_history_policy
from services.chat_read_state import mark_unread
from services.chat_titles import short_chat_title
from services.slack_errors import SlackReadIssue, object_unavailable
from services.slack_message_content import message_content
from services.slack_message_refs import SEARCH_DATE_OVERLAP, thread_root
from services.slack_reactions import process_reaction_event, save_reactions
from services.task_artifacts import resolve_user_files_root

logger = get_logger("slack_events")

_SLACK_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SLACK_TIMESTAMP_PATTERN = r"^\d{1,16}(?:\.\d{1,6})?$"
_TIMESTAMP = re.compile(SLACK_TIMESTAMP_PATTERN)
MISSING_SLACK_CONTENT = "Сообщение недоступно в Slack"


def _timestamp(value: Any) -> Decimal | None:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _id(value: Any) -> str | None:
    return value if isinstance(value, str) and _SLACK_ID.fullmatch(value) else None


def _mentioned(text: str, user_id: str) -> bool:
    return bool(re.search(r"<@" + re.escape(user_id) + r"(?:\|[^>]*)?>", text))


def chat_artifact_dir(chat_id: uuid.UUID) -> Path:
    return resolve_user_files_root() / "chats" / str(chat_id)


class DirectHistory(list[dict[str, Any]]):
    """История ЛС с признаком пропущенных, недоступных тредов."""

    def __init__(self, messages: Iterable[dict[str, Any]] = ()) -> None:
        super().__init__(messages)
        self.issues: list[SlackReadIssue] = []
        self.read_threads: set[str] = set()
        self.deferred_threads: set[str] = set()

    @property
    def skipped_threads(self) -> int:
        return len(self.issues)


async def direct_history(
    client: SlackClient,
    channel: str,
    *,
    oldest: str | None = None,
    include_older_threads: bool = False,
    deferred_threads: set[str] | None = None,
) -> DirectHistory:
    """История ЛС вместе с ответами внутри её тредов."""
    # История ограничена по времени; поиск подхватывает свежие ответы в старых корнях.
    messages = (
        await client.messages(channel, oldest=oldest) if oldest else await client.messages(channel)
    )
    cutoff = _timestamp(oldest)
    roots = list(messages)
    if cutoff is not None and include_older_threads:
        known = {item.get("ts") for item in messages}
        after = (
            (datetime.fromtimestamp(float(cutoff), UTC) - SEARCH_DATE_OVERLAP).date().isoformat()
        )
        for item in await client.search_conversation(channel, after_date=after):
            timestamp = _timestamp(item.get("ts"))
            if timestamp is None or timestamp <= cutoff:
                continue
            thread = thread_root(item)
            if isinstance(thread, str) and _timestamp(thread) is not None and thread not in known:
                roots.append({"ts": thread, "reply_count": 1, "latest_reply": item["ts"]})
                known.add(thread)
    result = DirectHistory(
        item
        for item in messages
        if cutoff is None or (_timestamp(item.get("ts")) or Decimal(0)) > cutoff
    )
    for message in roots:
        ts, count = message.get("ts"), message.get("reply_count")
        if (
            isinstance(ts, str)
            and _timestamp(ts) is not None
            and isinstance(count, int)
            and count > 0
        ):
            last_reply = _timestamp(message.get("latest_reply"))
            if cutoff is not None and last_reply is not None and last_reply <= cutoff:
                continue
            if deferred_threads and ts in deferred_threads:
                result.deferred_threads.add(ts)
                continue
            try:
                replies = (
                    await client.messages(channel, thread_ts=ts, oldest=oldest)
                    if oldest
                    else await client.messages(channel, thread_ts=ts)
                )
                result.read_threads.add(ts)
                result.extend(
                    item
                    for item in replies
                    if cutoff is None or (_timestamp(item.get("ts")) or Decimal(0)) > cutoff
                )
            except SlackError as exc:
                if not object_unavailable(exc):
                    raise
                result.issues.append(SlackReadIssue(channel, exc.slack_code, ts))
                logger.warning(
                    "slack_thread_skipped",
                    channel_id=channel,
                    thread_ts=ts,
                    slack_code=exc.slack_code,
                )

    return result


async def _attachments(
    client: SlackClient, chat: Chat, items: Any, expired: dict[str, dict[str, str]]
) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if not isinstance(item, dict) or not (file_id := _id(item.get("id"))):
            continue
        if file_id in expired:
            result.append(expired[file_id])
            continue
        name = str(item.get("name") or "file")[:200]
        # Имя Slack — только подпись; путь строится из проверенного file ID.
        suffix = Path(name).suffix[:16]
        suffix = suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,15}", suffix) else ""
        relative = f"slack/{file_id}{suffix}"
        directory = chat_artifact_dir(chat.id)
        target = directory / relative
        entry = {"id": file_id, "name": name, "path": relative, "status": "available"}
        if not target.is_file():
            url = item.get("url_private_download") or item.get("url_private")
            if not isinstance(url, str):
                entry.update(status="unavailable", error="Slack не предоставил адрес файла")
            else:
                try:
                    data = await client.download(url)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                    try:
                        temporary.write_bytes(data)
                        temporary.replace(target)
                    finally:
                        temporary.unlink(missing_ok=True)
                except (SlackError, OSError) as exc:
                    entry.update(status="unavailable", error=str(exc))
        result.append(entry)
    return result


async def _save_message(
    *,
    db: AsyncSession,
    client: SlackClient,
    chat: Chat,
    item: dict[str, Any],
    revision: str | None = None,
    include_reactions: bool = False,
    preserve_missing_files: bool = False,
) -> bool:
    ts = item.get("ts")
    timestamp = _timestamp(ts)
    if timestamp is None or not isinstance(ts, str):
        return False
    # Проверяем исходное время сообщения до чтения/скачивания вложений.
    # Поздняя правка или повтор события не должны восстанавливать очищенный текст.
    if chat.history_cleared_at is not None and timestamp <= Decimal(
        str(chat.history_cleared_at.timestamp())
    ):
        return False
    if not await chat_history_policy.message_allowed(
        db, chat, datetime.fromtimestamp(float(timestamp), UTC)
    ):
        return False
    author = _id(item.get("user")) or _id(item.get("bot_id")) or "Slack"
    edited = item.get("edited")
    modified = edited.get("ts") if isinstance(edited, dict) else None
    version = _timestamp(revision) or _timestamp(modified) or timestamp
    previous_message = await db.scalar(
        sa.select(ChatMessage)
        .where(ChatMessage.chat_id == chat.id, ChatMessage.slack_ts == ts)
        .execution_options(populate_existing=True)
    )
    previous = previous_message.attachments if previous_message else None
    blocks = item.get("blocks")
    if not isinstance(blocks, list):
        blocks = (
            previous_message.slack_blocks
            if previous_message and previous_message.slack_revision == version
            else []
        )
    normalized = {**item, "blocks": blocks}
    expired = {
        entry["id"]: entry
        for entry in previous or []
        if entry.get("status") == "expired" and "id" in entry
    }
    attachments = (
        previous or []
        if preserve_missing_files and "files" not in item
        else await _attachments(client, chat, item.get("files"), expired)
    )
    values = {
        "id": uuid.uuid4(),
        "chat_id": chat.id,
        "content": message_content(normalized),
        "slack_blocks": blocks,
        "author": author,
        "slack_ts": ts,
        "slack_revision": version,
        "created_at": datetime.fromtimestamp(float(timestamp), tz=UTC),
        "attachments": attachments,
        "deleted": False,
    }
    stmt = insert(ChatMessage).values(**values)
    result = await db.scalar(
        stmt.on_conflict_do_update(
            constraint="uq_chat_messages_slack_ts",
            set_={
                "content": stmt.excluded.content,
                "slack_blocks": stmt.excluded.slack_blocks,
                "author": stmt.excluded.author,
                "attachments": stmt.excluded.attachments,
                "slack_revision": stmt.excluded.slack_revision,
                "deleted": False,
            },
            where=sa.and_(
                sa.or_(
                    ChatMessage.slack_revision.is_(None),
                    ChatMessage.slack_revision < version,
                    sa.and_(
                        ChatMessage.slack_revision == version,
                        sa.or_(
                            ChatMessage.deleted.is_(False),
                            ChatMessage.content == MISSING_SLACK_CONTENT,
                        ),
                    ),
                ),
                sa.or_(
                    ChatMessage.content.is_distinct_from(stmt.excluded.content),
                    ChatMessage.slack_blocks.is_distinct_from(stmt.excluded.slack_blocks),
                    ChatMessage.author.is_distinct_from(stmt.excluded.author),
                    ChatMessage.attachments.is_distinct_from(stmt.excluded.attachments),
                    ChatMessage.slack_revision.is_distinct_from(stmt.excluded.slack_revision),
                    ChatMessage.deleted.is_(True),
                ),
            ),
        ).returning(ChatMessage.id)
    )
    if result is not None and (previous_message is None or (not modified and revision is None)):
        connection = await db.get(SlackConnection, chat.user_id)
        sent_at = datetime.fromtimestamp(float(timestamp), UTC)
        if connection and author != connection.slack_user_id:
            if not chat.slack_thread_ts and chat.hidden_at and sent_at > chat.hidden_at:
                chat.hidden = False
            if sent_at > chat.created_at:
                received_at = await db.scalar(
                    sa.select(ChatMessage.received_at).where(
                        ChatMessage.chat_id == chat.id, ChatMessage.slack_ts == ts
                    )
                )
                if received_at is not None:
                    await mark_unread(db, chat, received_at)
    reactions_changed = False
    if include_reactions:
        reactions_changed = await save_reactions(
            db, chat_id=chat.id, timestamp=ts, reactions=item.get("reactions")
        )
    return result is not None or reactions_changed


def _new_personal_mention_revision(
    *,
    event: dict[str, Any],
    item: dict[str, Any],
    user_id: str,
    hidden_at: datetime,
    previous_text: str | None = None,
) -> Decimal | None:
    text = item.get("text")
    if not isinstance(text, str) or not _mentioned(text, user_id):
        return None
    edited = item.get("edited")
    revision = (
        (
            _timestamp(event.get("event_ts"))
            or (_timestamp(edited.get("ts")) if isinstance(edited, dict) else None)
            or _timestamp(item.get("ts"))
        )
        if event.get("subtype") == "message_changed"
        else _timestamp(item.get("ts"))
    )
    if revision is None or revision <= Decimal(str(hidden_at.timestamp())):
        return None
    if event.get("subtype") == "message_changed":
        previous = event.get("previous_message")
        previous_text = previous.get("text") if isinstance(previous, dict) else previous_text
        if not isinstance(previous_text, str) or _mentioned(previous_text, user_id):
            return None
    return revision


async def _show_after_personal_mention(
    *,
    db: AsyncSession,
    chat: Chat,
    connection: SlackConnection,
    event: dict[str, Any],
    item: dict[str, Any],
    previous_text: str | None,
) -> None:
    assert chat.hidden_at is not None
    revision = _new_personal_mention_revision(
        event=event,
        item=item,
        user_id=connection.slack_user_id,
        hidden_at=chat.hidden_at,
        previous_text=previous_text,
    )
    if revision is None:
        return
    text = item.get("text")
    # A delayed edit cannot reveal a chat using content superseded by a newer revision or deletion.
    current = await db.execute(
        sa.select(ChatMessage.content, ChatMessage.slack_revision, ChatMessage.deleted).where(
            ChatMessage.chat_id == chat.id,
            ChatMessage.slack_ts == item.get("ts"),
        )
    )
    row = current.first()
    if row is None or row.deleted or row.content != text:
        return
    if row.slack_revision is not None and row.slack_revision > revision:
        return
    chat.hidden = False


async def process_event(
    *,
    db: AsyncSession,
    client: SlackClient,
    connection: SlackConnection,
    payload: dict[str, Any],
    from_history: bool = False,
    include_reactions: bool = False,
) -> None:
    event = payload.get("event")
    if not isinstance(event, dict):
        return
    event_channel = event.get("channel")
    if event.get("type") in ("reaction_added", "reaction_removed"):
        reaction_item = event.get("item")
        event_channel = reaction_item.get("channel") if isinstance(reaction_item, dict) else None
    if chat_history_policy.excluded(connection, event_channel):
        return
    if event.get("type") in ("reaction_added", "reaction_removed"):
        await process_reaction_event(db, client, connection=connection, event=event)
        return
    if event.get("type") != "message":
        return
    subtype = event.get("subtype")
    if subtype not in (
        None,
        "file_share",
        "bot_message",
        "thread_broadcast",
        "message_changed",
        "message_deleted",
    ):
        return
    channel = _id(event.get("channel"))
    if channel is None:
        return
    changed = event.get("message")
    item = changed if subtype == "message_changed" and isinstance(changed, dict) else event
    ts = event.get("deleted_ts") if subtype == "message_deleted" else item.get("ts")
    if _timestamp(ts) is None:
        return
    if subtype == "message_deleted":
        version = _timestamp(event.get("event_ts")) or _timestamp(ts)
        # Событие удаления обычно не содержит thread_ts. Находим сообщение
        # среди уже привязанных тредов канала, а не считаем его корнем треда.
        owned_chat_ids = list(
            (
                await db.scalars(
                    sa.select(Chat.id)
                    .where(
                        Chat.user_id == connection.user_id,
                        Chat.slack_team_id == connection.team_id,
                        Chat.slack_channel_id == channel,
                    )
                    .order_by(Chat.id)
                    .with_for_update()
                )
            ).all()
        )
        changed = await db.scalars(
            sa.update(ChatMessage)
            .where(
                ChatMessage.chat_id.in_(owned_chat_ids),
                ChatMessage.slack_ts == ts,
                sa.or_(ChatMessage.slack_revision.is_(None), ChatMessage.slack_revision < version),
            )
            .values(
                content="Сообщение удалено в Slack",
                slack_blocks=[],
                deleted=True,
                slack_revision=version,
                reactions=[],
            )
            .returning(ChatMessage.chat_id)
        )
        changed_chat_ids = list(changed)
        if changed_chat_ids:
            await db.execute(
                sa.update(Chat)
                .where(Chat.id.in_(changed_chat_ids))
                .values(updated_at=datetime.now(UTC))
            )
        return
    channel_type = event.get("channel_type") or item.get("channel_type")
    direct = channel.startswith("D") or channel_type in ("im", "mpim")
    if not direct and not channel_type:
        # Изменения сообщения могут приходить без channel_type; групповой ЛС
        # имеет ID с префиксом G, как и приватный канал.
        direct = bool(
            await db.scalar(
                sa.select(
                    sa.exists().where(
                        Chat.user_id == connection.user_id,
                        Chat.slack_team_id == connection.team_id,
                        Chat.slack_channel_id == channel,
                        Chat.slack_thread_ts == "",
                    )
                )
            )
        )
    message_timestamp = _timestamp(ts)
    if (
        direct
        and message_timestamp is not None
        and float(message_timestamp) < (await chat_history_policy.direct_cutoff(db)).timestamp()
    ):
        return
    thread = item.get("thread_ts") or event.get("thread_ts") or ts
    if not isinstance(thread, str) or _timestamp(thread) is None:
        return
    # ЛС — один чат; каналы — отдельный чат для каждого треда.
    thread_key = "" if direct else thread
    stmt = sa.select(Chat).where(
        Chat.user_id == connection.user_id,
        Chat.slack_team_id == connection.team_id,
        Chat.slack_channel_id == channel,
        Chat.slack_thread_ts == thread_key,
    )
    # Очистка и обработка события не должны одновременно менять файлы чата.
    chat = await db.scalar(stmt.with_for_update())
    created = False
    if chat is None:
        text = item.get("text")
        expired_thread = (
            await db.get(
                ExpiredSlackThread, (connection.user_id, connection.team_id, channel, thread_key)
            )
            if not direct
            else None
        )
        restored_history = None
        if expired_thread is not None and expired_thread.hidden_at is not None:
            mention_revision = _new_personal_mention_revision(
                event=event,
                item=item,
                user_id=connection.slack_user_id,
                hidden_at=expired_thread.hidden_at,
            )
            if mention_revision is None:
                return
            restored_history = await client.messages(channel, thread_ts=thread_key)
            current_found = False
            for historic in restored_history:
                if historic.get("ts") != ts:
                    continue
                current_found = True
                current_text = historic.get("text")
                if (
                    not isinstance(current_text, str)
                    or not _mentioned(current_text, connection.slack_user_id)
                    or historic.get("deleted")
                ):
                    return
            if not current_found:
                return
        if (
            not direct
            and (not isinstance(text, str) or not _mentioned(text, connection.slack_user_id))
            and expired_thread is None
        ):
            return
        title = short_chat_title(
            f"Slack {channel}: " + (text if isinstance(text, str) else "Личные сообщения")
        )
        values = {
            "id": uuid.uuid4(),
            "user_id": connection.user_id,
            "title": title,
            "draft": "",
            "slack_team_id": connection.team_id,
            "slack_channel_id": channel,
            "slack_thread_ts": thread_key,
            "slack_channel_type": str(channel_type or "")[:16],
        }
        new = await db.scalar(
            insert(Chat)
            .values(**values)
            .on_conflict_do_nothing(constraint="uq_chats_slack_thread")
            .returning(Chat.id)
        )
        chat = await db.scalar(stmt.with_for_update())
        if chat is None:
            raise RuntimeError("Не удалось создать чат Slack")
        if new is not None:
            created = True
            if expired_thread is not None:
                await db.delete(expired_thread)
            if restored_history is not None:
                history = restored_history
            elif direct:
                history = (
                    DirectHistory()
                    if from_history
                    else await direct_history(
                        client,
                        channel,
                        oldest=f"{(await chat_history_policy.direct_cutoff(db)).timestamp():.6f}",
                        include_older_threads=True,
                    )
                )
            else:
                history = await client.messages(channel, thread_ts=thread_key)
            for historic in sorted(history, key=lambda row: str(row.get("ts", ""))):
                await _save_message(
                    db=db, client=client, chat=chat, item=historic, include_reactions=True
                )
    previous_text = None
    if not from_history and chat.hidden and subtype == "message_changed":
        previous_text = await db.scalar(
            sa.select(ChatMessage.content).where(
                ChatMessage.chat_id == chat.id,
                ChatMessage.slack_ts == ts,
            )
        )
    changed_message = await _save_message(
        db=db,
        client=client,
        chat=chat,
        item=item,
        revision=event.get("event_ts") if subtype == "message_changed" else None,
        include_reactions=include_reactions,
    )
    if not from_history and chat.hidden and chat.hidden_at is not None:
        await _show_after_personal_mention(
            db=db,
            chat=chat,
            connection=connection,
            event=event,
            item=item,
            previous_text=previous_text,
        )
    if (created or changed_message) and (
        _id(item.get("user")) or _id(item.get("bot_id"))
    ) != connection.slack_user_id:
        sent_at = datetime.fromtimestamp(float(_timestamp(ts) or 0), UTC)
        if subtype != "message_changed" and (not from_history or sent_at > chat.created_at):
            received_at = await db.scalar(
                sa.select(ChatMessage.received_at).where(
                    ChatMessage.chat_id == chat.id, ChatMessage.slack_ts == ts
                )
            )
            if received_at is not None:
                await mark_unread(db, chat, received_at)
    if created or changed_message:
        chat.updated_at = datetime.now(UTC)
