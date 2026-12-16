"""Очистка не должна затрагивать снимок работающего агента."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage, SlackConnection, SlackEvent
from db.models.users import User
from services import chat_retention
from services.slack_events import process_event
from tests.test_slack_events import FakeSlack


async def test_old_snapshots_skip_active_generation(
    db_session: AsyncSession, current_user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    active_id, stale_id = uuid.uuid4(), uuid.uuid4()
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Чат",
        generation_status="running",
        generation_id=active_id,
    )
    db_session.add(chat)
    await db_session.commit()
    monkeypatch.setattr(chat_retention, "project_root", lambda: tmp_path)
    root = tmp_path / "snapshots" / str(chat.id)
    active, stale, fresh = root / str(active_id), root / str(stale_id), root / str(uuid.uuid4())
    for directory in (active, stale, fresh):
        directory.mkdir(parents=True)
    old_time = (now - timedelta(days=3)).timestamp()
    for directory in (active, stale):
        os.utime(directory, (old_time, old_time))

    assert await chat_retention.purge_chat_snapshots(db_session, now=now) == 1
    assert active.is_dir()
    assert not stale.exists()
    assert fresh.is_dir()


async def test_chat_and_artifact_retention(
    db_session: AsyncSession, current_user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(chat_retention, "project_root", lambda: tmp_path / "project")
    monkeypatch.setattr(chat_retention, "resolve_sessions_root", lambda: tmp_path / "sessions")
    monkeypatch.setattr(
        chat_retention, "chat_artifact_dir", lambda chat_id: tmp_path / str(chat_id)
    )
    monkeypatch.setenv("CHAT_ARTIFACT_RETENTION_DAYS", "30")
    monkeypatch.setenv("CHAT_HISTORY_RETENTION_DAYS", "180")
    old_files = Chat(
        id=uuid.uuid4(), user_id=current_user.id, title="Файлы", updated_at=now - timedelta(days=40)
    )
    old_chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="История",
        updated_at=now - timedelta(days=200),
    )
    draft = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Черновик",
        draft="важно",
        updated_at=now - timedelta(days=200),
    )
    active = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Активный",
        generation_status="running",
        updated_at=now - timedelta(days=200),
    )
    db_session.add_all([old_files, old_chat, draft, active])
    db_session.add(
        ChatMessage(
            chat_id=old_files.id,
            content="файл",
            author="U1",
            attachments=[
                {"id": "F1", "status": "available", "name": "a.txt", "path": "slack/F1.txt"}
            ],
        )
    )
    await db_session.commit()
    for chat in (old_files, old_chat, draft, active):
        directory = tmp_path / str(chat.id)
        directory.mkdir()
        (directory / "file").write_text("data")

    assert await chat_retention.purge_old_chats(db_session, now=now) == (1, 1)
    assert not (tmp_path / str(old_files.id)).exists()
    assert not (tmp_path / str(old_chat.id)).exists()
    assert (tmp_path / str(draft.id)).exists()
    assert (tmp_path / str(active.id)).exists()
    assert await db_session.get(Chat, old_chat.id) is None
    message = await db_session.scalar(
        sa.select(ChatMessage).where(ChatMessage.chat_id == old_files.id)
    )
    assert message is not None and message.attachments[0]["status"] == "expired"


async def test_expired_slack_thread_is_recreated_from_new_event(
    db_session: AsyncSession, current_user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(chat_retention, "project_root", lambda: tmp_path / "project")
    monkeypatch.setattr(chat_retention, "resolve_sessions_root", lambda: tmp_path / "sessions")
    monkeypatch.setattr(
        chat_retention, "chat_artifact_dir", lambda chat_id: tmp_path / str(chat_id)
    )
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    previous = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Старый тред",
        slack_team_id="T1",
        slack_channel_id="C1",
        slack_thread_ts="100.000001",
        updated_at=now - timedelta(days=200),
    )
    db_session.add_all([connection, previous])
    await db_session.commit()
    await chat_retention.purge_old_chats(db_session, now=now)
    assert await db_session.get(Chat, previous.id) is None
    event = {
        "event": {
            "type": "message",
            "channel": "C1",
            "channel_type": "channel",
            "thread_ts": "100.000001",
            "ts": "100.000002",
            "user": "U2",
            "text": "Снова вопрос",
        }
    }
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    restored = await db_session.scalar(sa.select(Chat).where(Chat.slack_thread_ts == "100.000001"))
    assert restored is not None and restored.id != previous.id
    messages = list(
        (
            await db_session.scalars(
                sa.select(ChatMessage).where(ChatMessage.chat_id == restored.id)
            )
        ).all()
    )
    assert {message.slack_ts for message in messages} == {"100.000001", "100.000002"}


async def test_missing_artifacts_are_not_reported_as_available(
    db_session: AsyncSession, current_user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(
        chat_retention, "chat_artifact_dir", lambda chat_id: tmp_path / str(chat_id)
    )
    monkeypatch.setenv("CHAT_ARTIFACT_RETENTION_DAYS", "30")
    monkeypatch.setenv("CHAT_HISTORY_RETENTION_DAYS", "180")
    chat = Chat(
        id=uuid.uuid4(), user_id=current_user.id, title="Чат", updated_at=now - timedelta(days=40)
    )
    message = ChatMessage(
        chat_id=chat.id,
        author="U1",
        content="Файл",
        attachments=[{"id": "F1", "status": "available"}],
    )
    db_session.add_all([chat, message])
    await db_session.commit()
    await chat_retention.purge_old_chats(db_session, now=now)
    await db_session.refresh(message)
    assert message.attachments[0]["status"] == "expired"


async def test_retention_removes_processed_events_but_keeps_pending(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    monkeypatch.setenv("CHAT_HISTORY_RETENTION_DAYS", "180")
    for event_id, status, age in [
        ("old-done", "done", 200),
        ("old-queued", "queued", 200),
        ("new-done", "done", 10),
    ]:
        db_session.add(
            SlackEvent(
                event_id=event_id,
                team_id="T1",
                payload={},
                status=status,
                created_at=now - timedelta(days=age),
            )
        )
    await db_session.commit()
    await chat_retention.purge_old_chats(db_session, now=now)
    assert await db_session.get(SlackEvent, "old-done") is None
    assert await db_session.get(SlackEvent, "old-queued") is not None
    assert await db_session.get(SlackEvent, "new-done") is not None


class TestEventRetention:
    @pytest.mark.parametrize("age", [31, 29])
    @pytest.mark.parametrize("status", ["done", "failed", "queued", "processing"])
    async def test_terminal_event_expiry(
        self, *, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, age: int, status: str
    ) -> None:
        now = datetime.now(UTC)
        from services.system_settings import get_system_settings
        settings = await get_system_settings(db_session)
        settings.chat_history_retention_days = 30
        await db_session.commit()
        db_session.add(
            SlackEvent(
                event_id="retention",
                team_id="T1",
                status=status,
                payload={"event": {"text": "Содержимое переписки"}},
                created_at=now - timedelta(days=age),
            )
        )
        await db_session.commit()
        await chat_retention.purge_old_chats(db_session, now=now)
        should_expire = age > 30 and status in ("done", "failed")
        assert (await db_session.get(SlackEvent, "retention") is None) == should_expire


class TestSharedCodeRetention:
    async def test_purging_chat_keeps_shared_repositories(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "files"))
        monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "config"))
        now = datetime.now(UTC)
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Старый чат",
            updated_at=now - timedelta(days=200),
        )
        db_session.add(chat)
        await db_session.commit()
        shared = tmp_path / "repos/chats/repositories/service"
        shared.mkdir(parents=True)
        (shared / "code.txt").write_text("общий код")
        workspace = tmp_path / "repos/chats/sessions" / str(chat.id)
        workspace.mkdir(parents=True)
        (workspace / "linked-code").symlink_to(shared, target_is_directory=True)
        await chat_retention.purge_old_chats(db_session, now=now)
        assert not workspace.exists()
        assert (shared / "code.txt").read_text() == "общий код"
