"""Очистка истории, файлов и сессий чатов по срокам хранения."""

from __future__ import annotations

import os
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.chats import Chat, ChatMessage, ExpiredSlackThread, SlackEvent, SlackMetadata
from db.models.settings import (
    DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS,
    DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS,
    SYSTEM_SETTINGS_ROW_ID,
    SystemSettings,
)
from services.chat_generation import ACTIVE_GENERATION
from services.chat_paths import legacy_project_root as project_root
from services.chat_paths import session_directory
from services.claude_config import resolve_sessions_root
from services.slack_event_queue import SlackEventStatus
from services.slack_events import SLACK_TIMESTAMP_PATTERN, chat_artifact_dir

SNAPSHOT_RETENTION_DAYS = 2
ARTIFACT_RETENTION_DAYS = 30
CHAT_RETENTION_DAYS = 180
RETENTION_BATCH_SIZE = 100
logger = get_logger("chat_retention")


def retention_days(name: str, default: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} должен быть не меньше 1")
    return value


def _remove_directory(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _remove_session(chat_id: uuid.UUID) -> None:
    for directory in (
        resolve_sessions_root() / "chats" / str(chat_id),
        session_directory(chat_id),
        project_root() / "workspaces" / str(chat_id),
        project_root() / "snapshots" / str(chat_id),
    ):
        _remove_directory(directory)


async def _remember_thread(db: AsyncSession, chat: Chat) -> None:
    if chat.slack_team_id and chat.slack_channel_id and chat.slack_thread_ts:
        await db.execute(
            insert(ExpiredSlackThread)
            .values(
                user_id=chat.user_id,
                team_id=chat.slack_team_id,
                channel_id=chat.slack_channel_id,
                thread_ts=chat.slack_thread_ts,
                hidden_at=chat.hidden_at if chat.hidden else None,
            )
            .on_conflict_do_nothing()
        )


def _prune_artifacts(
    chat_id: uuid.UUID,
    retained_attachments: list[list[dict[str, str]]],
    *,
    expired_paths: set[str],
    cutoff: datetime,
) -> None:
    """
    Удаляет только файлы, не используемые оставшимися сообщениями; ссылки не обходит.
    """
    root = chat_artifact_dir(chat_id)
    if root.is_symlink():
        root.unlink()
        return
    if not root.is_dir():
        return
    keep = {
        item["path"]
        for attachments in retained_attachments
        for item in attachments
        if "path" in item
    }

    def visit(directory: Path) -> None:
        for path in directory.iterdir():
            if path.is_symlink():
                path.unlink()
            elif path.is_dir():
                visit(path)
                if not any(path.iterdir()):
                    path.rmdir()
            else:
                relative = path.relative_to(root).as_posix()
                if relative not in keep and (
                    relative in expired_paths or path.stat().st_mtime <= cutoff.timestamp()
                ):
                    path.unlink(missing_ok=True)

    visit(root)


def expired_event_conditions(
    *,
    user_id: uuid.UUID,
    chat_id: uuid.UUID,
    team_id: str,
    channel_id: str,
    thread_ts: str | None,
    cutoff: datetime | None = None,
) -> list[sa.ColumnElement[bool]]:
    """
    Одинаковый отбор просроченного текста для очистки и резервной копии.
    """
    event = SlackEvent.payload["event"]
    channel = sa.func.coalesce(event["channel"].astext, event["item"]["channel"].astext)
    message_ts = sa.func.coalesce(
        event["message"]["ts"].astext,
        event["deleted_ts"].astext,
        event["item"]["ts"].astext,
        event["ts"].astext,
    )
    conditions = [
        SlackEvent.user_id == user_id,
        SlackEvent.team_id == team_id,
        channel == channel_id,
        SlackEvent.status.in_((SlackEventStatus.DONE, SlackEventStatus.FAILED)),
    ]
    if thread_ts:
        thread = sa.func.coalesce(
            event["message"]["thread_ts"].astext,
            event["thread_ts"].astext,
            message_ts,
        )
        conditions.append(
            sa.or_(
                thread == thread_ts,
                message_ts.in_(
                    sa.select(ChatMessage.slack_ts).where(
                        ChatMessage.chat_id == chat_id,
                        ChatMessage.slack_ts.is_not(None),
                    )
                ),
            )
        )
    elif cutoff is not None:
        timestamp = sa.case(
            (message_ts.op("~")(SLACK_TIMESTAMP_PATTERN), sa.cast(message_ts, sa.Numeric)),
            else_=sa.extract("epoch", SlackEvent.created_at),
        )
        conditions.append(timestamp <= cutoff.timestamp())
    return conditions


async def _expire_event_text(
    db: AsyncSession,
    chat: Chat,
    *,
    cutoff: datetime | None = None,
) -> None:
    """
    Оставляет ключ дедупликации, очищая текст завершённых событий владельца.
    """
    if not chat.slack_team_id or not chat.slack_channel_id:
        return
    await db.execute(
        sa.update(SlackEvent)
        .where(
            *expired_event_conditions(
                user_id=chat.user_id,
                chat_id=chat.id,
                team_id=chat.slack_team_id,
                channel_id=chat.slack_channel_id,
                thread_ts=chat.slack_thread_ts,
                cutoff=cutoff,
            )
        )
        .values(
            payload={},
            error=None,
            status=SlackEventStatus.DONE,
            next_retry_at=None,
        )
    )


async def _trim_hidden_direct(db: AsyncSession, chat: Chat, *, cutoff: datetime) -> bool:
    # Исходное время Slack, а для локальных блоков — время получения.
    timestamp = sa.case(
        (ChatMessage.slack_ts.is_not(None), ChatMessage.created_at),
        else_=ChatMessage.received_at,
    )
    old = sa.and_(ChatMessage.chat_id == chat.id, timestamp <= cutoff)
    old_attachments = list((await db.scalars(sa.select(ChatMessage.attachments).where(old))).all())
    remaining = list(
        (
            await db.scalars(
                sa.select(ChatMessage.attachments).where(
                    ChatMessage.chat_id == chat.id,
                    timestamp > cutoff,
                )
            )
        ).all()
    )
    expired_paths = {
        item["path"] for attachments in old_attachments for item in attachments if "path" in item
    }
    _prune_artifacts(chat.id, remaining, expired_paths=expired_paths, cutoff=cutoff)
    # Полный запрос содержит копии более ранней переписки.
    # Сохраняем свежий результат, но не диагностический снимок старого контекста.
    await db.execute(
        sa.update(ChatMessage)
        .where(
            ChatMessage.chat_id == chat.id,
            ChatMessage.rendered_prompt.is_not(None),
        )
        .values(rendered_prompt=None)
    )
    await _expire_event_text(db, chat, cutoff=cutoff)
    if old_attachments:
        _remove_session(chat.id)
        await db.execute(sa.delete(ChatMessage).where(old))
        await db.execute(
            sa.update(Chat)
            .where(Chat.id == chat.id)
            .values(
                history_cleared_at=max(chat.history_cleared_at, cutoff)
                if chat.history_cleared_at
                else cutoff,
                session_id=None,
                session_system_prompt=None,
                llm_account_id=None,
                generation_id=None,
                generation_prompt=None,
                generation_input_encrypted=None,
                generation_error=None,
                generation_status="idle",
                generation_started_at=None,
                generation_next_attempt_at=None,
                repository_versions=[],
                delivery_status=None,
                delivery_text=None,
                delivery_error=None,
                updated_at=Chat.updated_at,
            )
        )
    elif chat.history_cleared_at is None or chat.history_cleared_at < cutoff:
        # Барьер в пустом чате также защищает от повтора старых событий Slack.
        await db.execute(
            sa.update(Chat)
            .where(Chat.id == chat.id)
            .values(history_cleared_at=cutoff, updated_at=Chat.updated_at)
        )
    return bool(old_attachments)


async def _purge_hidden_thread(db: AsyncSession, chat: Chat, *, cutoff: datetime) -> bool:
    if chat.hidden_at is None or chat.hidden_at > cutoff:
        return False
    await _remember_thread(db, chat)
    await _expire_event_text(db, chat)
    _remove_directory(chat_artifact_dir(chat.id))
    _remove_session(chat.id)
    await db.delete(chat)
    return True


async def purge_hidden_chats(db: AsyncSession, *, now: datetime) -> tuple[int, int]:
    """
    Отдельные сроки скрытых чатов; запись удаляется только после успешной очистки диска.
    """
    settings = await db.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID, populate_existing=True)
    direct_days = (
        settings.chat_hidden_direct_retention_days
        if settings
        else DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS
    )
    thread_days = (
        settings.chat_hidden_thread_retention_days
        if settings
        else DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS
    )
    direct_cutoff, thread_cutoff = (
        now - timedelta(days=direct_days),
        now - timedelta(days=thread_days),
    )
    after: uuid.UUID | None = None
    removed = trimmed = 0
    while True:
        query = (
            sa.select(Chat.id)
            .where(Chat.hidden.is_(True))
            .order_by(Chat.id)
            .limit(RETENTION_BATCH_SIZE)
        )
        if after is not None:
            query = query.where(Chat.id > after)
        ids = list((await db.scalars(query)).all())
        if not ids:
            break
        for chat_id in ids:
            chat = await db.scalar(
                sa.select(Chat)
                .where(Chat.id == chat_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            if (
                chat is None
                or not chat.hidden
                or chat.generation_status in ACTIVE_GENERATION
                or chat.delivery_status in ("sending", "unknown")
            ):
                await db.commit()
                continue
            try:
                if chat.slack_thread_ts:
                    removed += int(await _purge_hidden_thread(db, chat, cutoff=thread_cutoff))
                else:
                    trimmed += int(await _trim_hidden_direct(db, chat, cutoff=direct_cutoff))
                await db.commit()
            except OSError:
                await db.rollback()
                logger.warning("hidden_chat_cleanup_failed", chat_id=str(chat_id))
        after = ids[-1]
    return trimmed, removed


async def purge_old_chats(db: AsyncSession, *, now: datetime) -> tuple[int, int]:
    """
    Очищает файлы и историю по отдельным срокам, сохраняя активные чаты и черновики.
    """
    await db.execute(
        sa.delete(SlackMetadata).where(SlackMetadata.expires_at < now - timedelta(days=30))
    )
    hidden_trimmed, hidden_removed = await purge_hidden_chats(db, now=now)
    logger.info("hidden_chat_data_purged", trimmed=hidden_trimmed, removed=hidden_removed)
    artifact_days = retention_days("CHAT_ARTIFACT_RETENTION_DAYS", ARTIFACT_RETENTION_DAYS)
    from services.system_settings import get_system_settings

    chat_days = (await get_system_settings(db)).chat_history_retention_days
    cutoff = now - timedelta(days=min(artifact_days, chat_days) if chat_days else artifact_days)
    ids = list(
        (
            await db.scalars(
                sa.select(Chat.id).where(Chat.hidden.is_(False), Chat.updated_at < cutoff)
            )
        ).all()
    )
    artifacts_removed, chats_removed = 0, hidden_removed
    for chat_id in ids:
        chat = await db.scalar(
            sa.select(Chat).where(Chat.id == chat_id).with_for_update(skip_locked=True)
        )
        if chat is None:
            continue
        if (
            chat.hidden
            or chat.generation_status in ACTIVE_GENERATION
            or chat.delivery_status in ("sending", "unknown")
            or chat.draft.strip()
            or chat.draft_attachments
            or chat.prompt_attachments
            or chat.reply_prompt.strip()
        ):
            await db.commit()
            continue
        if chat_days and chat.updated_at < now - timedelta(days=chat_days):
            await _remember_thread(db, chat)
            _remove_directory(chat_artifact_dir(chat.id))
            _remove_session(chat.id)
            await db.delete(chat)
            chats_removed += 1
            await db.commit()
            continue
        if chat.updated_at < now - timedelta(days=artifact_days):
            root = chat_artifact_dir(chat.id)
            messages = list(
                (
                    await db.scalars(sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id))
                ).all()
            )
            for message in messages:
                message.attachments = [
                    {**item, "status": "expired", "error": "Срок хранения файла истёк"}
                    if item.get("status") == "available"
                    else item
                    for item in message.attachments
                ]
            if root.exists() or root.is_symlink():
                _remove_directory(root)
                artifacts_removed += 1
        await db.commit()
    # Завершённые и окончательно ошибочные события содержат текст сообщений:
    # ручной повтор доступен только в пределах срока хранения истории.
    # Ожидающие и обрабатываемые события сохраняются.
    if chat_days:
        await db.execute(
            sa.delete(SlackEvent).where(
                SlackEvent.status.in_((SlackEventStatus.DONE, SlackEventStatus.FAILED)),
                SlackEvent.created_at < now - timedelta(days=chat_days),
            )
        )
    await db.commit()
    return artifacts_removed, chats_removed


def _uuid(name: str) -> uuid.UUID | None:
    try:
        value = uuid.UUID(name)
        return value if str(value) == name else None
    except ValueError:
        return None


async def purge_chat_snapshots(
    db: AsyncSession, *, now: datetime, retention_days: int = SNAPSHOT_RETENTION_DAYS
) -> int:
    """
    Удаляет старые снимки, кроме принадлежащих активной генерации.

    Строка чата блокируется до удаления, чтобы очередь генерации не могла
    изменить состояние между проверкой и очисткой. Неизвестные имена и
    символьные ссылки не обходятся.
    """
    if retention_days < 1:
        raise ValueError("Срок хранения снимков должен быть не меньше одного дня")
    root = project_root() / "snapshots"
    if not root.is_dir():
        return 0
    cutoff = (now - timedelta(days=retention_days)).timestamp()
    removed = 0
    for chat_dir in root.iterdir():
        chat_id = _uuid(chat_dir.name)
        if chat_id is None or chat_dir.is_symlink() or not chat_dir.is_dir():
            continue
        for snapshot in chat_dir.iterdir():
            run_id = _uuid(snapshot.name)
            if run_id is None or snapshot.is_symlink() or not snapshot.is_dir():
                continue
            try:
                if snapshot.stat().st_mtime >= cutoff:
                    continue
            except FileNotFoundError:
                continue
            chat = await db.scalar(
                sa.select(Chat).where(Chat.id == chat_id).with_for_update(skip_locked=True)
            )
            if chat is None:
                # Отсутствующую строку нельзя отличить от занятой без отдельной проверки.
                exists = await db.scalar(sa.select(sa.exists().where(Chat.id == chat_id)))
                if exists:
                    await db.commit()
                    continue
            elif chat.generation_status in ACTIVE_GENERATION and chat.generation_id == run_id:
                await db.commit()
                continue
            try:
                shutil.rmtree(snapshot)
                removed += 1
            except FileNotFoundError:
                pass
            await db.commit()
        try:
            os.rmdir(chat_dir)
        except OSError:
            pass
    return removed
