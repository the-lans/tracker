"""Очистка оставленных после сбоя снимков репозиториев чатов."""

from __future__ import annotations

import os
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage, ExpiredSlackThread, SlackEvent, SlackMetadata
from services.chat_generation import ACTIVE_GENERATION
from services.chat_workspace import project_root
from services.claude_config import resolve_sessions_root
from services.slack_event_queue import SlackEventStatus
from services.slack_events import chat_artifact_dir

SNAPSHOT_RETENTION_DAYS = 2
ARTIFACT_RETENTION_DAYS = 30
CHAT_RETENTION_DAYS = 180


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


async def purge_old_chats(db: AsyncSession, *, now: datetime) -> tuple[int, int]:
    """Очищает файлы и историю по отдельным срокам, сохраняя активные чаты и черновики."""
    await db.execute(
        sa.delete(SlackMetadata).where(SlackMetadata.expires_at < now - timedelta(days=30))
    )
    artifact_days = retention_days("CHAT_ARTIFACT_RETENTION_DAYS", ARTIFACT_RETENTION_DAYS)
    chat_days = retention_days("CHAT_HISTORY_RETENTION_DAYS", CHAT_RETENTION_DAYS)
    cutoff = now - timedelta(days=min(artifact_days, chat_days))
    ids = list((await db.scalars(sa.select(Chat.id).where(Chat.updated_at < cutoff))).all())
    artifacts_removed = chats_removed = 0
    for chat_id in ids:
        chat = await db.scalar(
            sa.select(Chat).where(Chat.id == chat_id).with_for_update(skip_locked=True)
        )
        if chat is None:
            continue
        if (
            chat.generation_status in ACTIVE_GENERATION
            or chat.delivery_status in ("sending", "unknown")
            or chat.draft.strip()
        ):
            await db.commit()
            continue
        if chat.updated_at < now - timedelta(days=chat_days):
            if chat.slack_team_id and chat.slack_channel_id and chat.slack_thread_ts:
                await db.execute(
                    insert(ExpiredSlackThread)
                    .values(
                        user_id=chat.user_id,
                        team_id=chat.slack_team_id,
                        channel_id=chat.slack_channel_id,
                        thread_ts=chat.slack_thread_ts,
                    )
                    .on_conflict_do_nothing()
                )
            _remove_directory(chat_artifact_dir(chat.id))
            _remove_directory(resolve_sessions_root() / "chats" / str(chat.id))
            _remove_directory(project_root() / "workspaces" / str(chat.id))
            _remove_directory(project_root() / "snapshots" / str(chat.id))
            if chat.hidden:
                # Оставляем личную привязку и видимость, но не старый текст и контекст сессии.
                await db.execute(sa.delete(ChatMessage).where(ChatMessage.chat_id == chat.id))
                await db.execute(
                    sa.update(Chat)
                    .where(Chat.id == chat.id)
                    .values(
                        history_cleared_at=now,
                        session_id=None,
                        generation_id=None,
                        generation_prompt=None,
                        generation_input_encrypted=None,
                        generation_error=None,
                        generation_status="idle",
                        generation_next_attempt_at=None,
                        delivery_status=None,
                        delivery_text=None,
                        delivery_error=None,
                        repository_versions=[],
                        updated_at=Chat.updated_at,
                    )
                )
            else:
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
    """Удаляет старые снимки, кроме принадлежащих активной генерации.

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
