"""Скрытые переписки: сроки хранения, файловая очистка, упоминания."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient
from db.models.chats import Chat, ChatMessage, ExpiredSlackThread, SlackConnection, SlackEvent
from db.models.users import User
from services import chat_retention
from services.chat_paths import session_directory
from services.slack_events import _save_message, chat_artifact_dir, process_event
from services.system_settings import get_system_settings
from tests.test_slack_events import FakeSlack

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)


class CurrentSlack(FakeSlack):
    """История Slack включает текущее событие, как после успешной доставки."""

    def __init__(self, current: dict[str, Any]) -> None:
        self.current = current

    async def messages(
        self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
    ) -> list[dict[str, Any]]:
        return [*await super().messages(channel, thread_ts=thread_ts), self.current]


@pytest.fixture(autouse=True)
def isolated_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "config"))


class TestHiddenDirectRetention:
    async def test_dates_files_and_session(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.chat_hidden_direct_retention_days = 7
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="ЛС",
            hidden=True,
            hidden_at=NOW,
            draft="сохранить",
            session_id="old",
            session_system_prompt="old",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(chat)
        await db_session.flush()
        for i, age, local in [(1, 8, False), (2, 7, False), (3, 8, True), (4, 1, False)]:
            db_session.add(
                ChatMessage(
                    chat_id=chat.id,
                    content=str(i),
                    author="U2",
                    slack_ts=None if local else str(i),
                    created_at=NOW if local else NOW - timedelta(days=age),
                    received_at=NOW - timedelta(days=age) if local else NOW,
                    attachments=[{"path": "slack/shared.txt"}]
                    if i == 4
                    else [{"path": "slack/old.txt"}],
                )
            )
        await db_session.commit()
        root = chat_artifact_dir(chat.id)
        (root / "slack").mkdir(parents=True)
        (root / "slack/old.txt").write_text("old")
        (root / "slack/shared.txt").write_text("keep")
        session = session_directory(chat.id)
        session.mkdir(parents=True)
        (session / "access_task.txt").write_text("test")
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (1, 0)
        await db_session.refresh(chat)
        assert chat.hidden and chat.draft == "сохранить"
        assert chat.session_id is None and chat.session_system_prompt is None
        assert chat.history_cleared_at == NOW - timedelta(days=7)
        assert list((await db_session.scalars(sa.select(ChatMessage.content))).all()) == ["4"]
        assert not (root / "slack/old.txt").exists()
        assert (root / "slack/shared.txt").read_text() == "keep"
        assert not session.exists()
        assert not await _save_message(
            db=db_session,
            client=FakeSlack(),  # type: ignore[arg-type]
            chat=chat,
            item={
                "ts": str((NOW - timedelta(days=8)).timestamp()),
                "text": "повтор",
                "user": "U2",
            },
        )
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, 0)

    async def test_orphaned_outputs_expire(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:

        chat = Chat(id=uuid.uuid4(), user_id=current_user.id, title="Пустой ЛС", hidden=True)
        db_session.add(chat)
        await db_session.commit()
        root = chat_artifact_dir(chat.id)
        root.mkdir(parents=True)
        old, fresh = root / "old-output.txt", root / "fresh-output.txt"
        old.write_text("old")
        fresh.write_text("fresh")
        ts = (NOW - timedelta(days=16)).timestamp()
        os.utime(old, (ts, ts))
        ts = (NOW - timedelta(days=1)).timestamp()
        os.utime(fresh, (ts, ts))
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, 0)
        assert not old.exists() and fresh.exists()
        await db_session.refresh(chat)
        assert chat.history_cleared_at == NOW - timedelta(days=15)

    async def test_batches_preserve_visible_chats(
        self,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(chat_retention, "RETENTION_BATCH_SIZE", 2)
        chats = [
            Chat(id=uuid.uuid4(), user_id=current_user.id, title=str(i), hidden=i < 5)
            for i in range(6)
        ]
        db_session.add_all(chats)
        await db_session.flush()
        for chat in chats:
            db_session.add(
                ChatMessage(
                    chat_id=chat.id,
                    content="old",
                    author="U2",
                    received_at=NOW - timedelta(days=20),
                )
            )
        await db_session.commit()
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (5, 0)
        messages = list((await db_session.scalars(sa.select(ChatMessage))).all())
        assert len(messages) == 1 and messages[0].chat_id == chats[-1].id

    async def test_barrier_never_moves_backwards(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        barrier = NOW - timedelta(days=2)
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="ЛС",
            hidden=True,
            history_cleared_at=barrier,
        )
        db_session.add(chat)
        await db_session.flush()
        db_session.add(
            ChatMessage(
                chat_id=chat.id, author="Я", content="old", received_at=NOW - timedelta(days=20)
            )
        )
        await db_session.commit()
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (1, 0)
        await db_session.refresh(chat)
        assert chat.history_cleared_at == barrier


class TestHiddenThreadRetention:
    @pytest.mark.parametrize(
        "status,delivery",
        [("running", None), ("queued", None), ("idle", "sending"), ("idle", "unknown")],
    )
    async def test_busy_chat_is_preserved(
        self, db_session: AsyncSession, current_user: User, status: str, delivery: str | None
    ) -> None:
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Тред",
            hidden=True,
            hidden_at=NOW - timedelta(days=40),
            slack_thread_ts="1.0",
            generation_status=status,
            delivery_status=delivery,
        )
        db_session.add(chat)
        await db_session.commit()
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, 0)
        assert await db_session.get(Chat, chat.id) is not None

    @pytest.mark.parametrize(
        "age,hidden,removed", [(30, True, True), (29, True, False), (40, False, False)]
    )
    async def test_expiry_uses_hidden_at(
        self, db_session: AsyncSession, current_user: User, age: int, hidden: bool, removed: bool
    ) -> None:
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Тред",
            hidden=hidden,
            hidden_at=NOW - timedelta(days=age),
            updated_at=NOW,
            draft="черновик",
            slack_team_id="T1",
            slack_channel_id="C1",
            slack_thread_ts="100.000001",
        )
        db_session.add(chat)
        await db_session.commit()
        root = chat_artifact_dir(chat.id)
        root.mkdir(parents=True)
        (root / "file").write_text("data")
        session = session_directory(chat.id)
        shared = session.parent.parent / "repositories/service"
        shared.mkdir(parents=True)
        (shared / "code").write_text("keep")
        session.mkdir(parents=True)
        (session / "repos").symlink_to(shared, target_is_directory=True)
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, int(removed))
        assert (await db_session.get(Chat, chat.id) is None) == removed
        assert root.exists() != removed and session.exists() != removed
        assert (shared / "code").read_text() == "keep"
        marker = await db_session.get(
            ExpiredSlackThread, (current_user.id, "T1", "C1", "100.000001")
        )
        assert (marker is not None) == removed
        if marker:
            assert marker.hidden_at == NOW - timedelta(days=age)

    async def test_file_failure_is_retried(
        self, db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        chat_id = uuid.uuid4()
        db_session.add(
            Chat(
                id=chat_id,
                user_id=current_user.id,
                title="Тред",
                hidden=True,
                hidden_at=NOW - timedelta(days=40),
                slack_thread_ts="1.0",
            )
        )
        await db_session.commit()
        original = chat_retention._remove_session

        def fail(_chat_id: uuid.UUID) -> None:
            raise OSError("temporary")

        monkeypatch.setattr(chat_retention, "_remove_session", fail)
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, 0)
        assert await db_session.get(Chat, chat_id) is not None
        monkeypatch.setattr(chat_retention, "_remove_session", original)
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, 1)
        assert await db_session.get(Chat, chat_id) is None

    async def test_custom_retention(self, db_session: AsyncSession, current_user: User) -> None:
        settings = await get_system_settings(db_session)
        settings.chat_hidden_thread_retention_days = 2
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Тред",
            hidden=True,
            hidden_at=NOW - timedelta(days=2),
            slack_thread_ts="100.0",
        )
        db_session.add(chat)
        await db_session.commit()
        assert await chat_retention.purge_hidden_chats(db_session, now=NOW) == (0, 1)
        assert await db_session.get(Chat, chat.id) is None


class TestThreadRestore:
    @pytest.mark.parametrize(
        "kind,restore",
        [
            ("ordinary", False),
            ("old-mention", False),
            ("new-mention", True),
            ("edit-existing-mention", False),
            ("new-edit-mention", True),
            ("history-old-mention", False),
            ("history-new-mention", True),
        ],
    )
    async def test_new_mention_is_required(
        self, db_session: AsyncSession, current_user: User, kind: str, restore: bool
    ) -> None:
        hidden_at = NOW - timedelta(days=40)
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add_all(
            [
                connection,
                ExpiredSlackThread(
                    user_id=current_user.id,
                    team_id="T1",
                    channel_id="C1",
                    thread_ts="100.000001",
                    hidden_at=hidden_at,
                ),
            ]
        )
        await db_session.commit()
        ts = str((hidden_at + timedelta(days=-1 if "old-mention" in kind else 1)).timestamp())
        event: dict[str, Any] = {
            "type": "message",
            "channel": "C1",
            "channel_type": "channel",
            "thread_ts": "100.000001",
            "ts": ts,
            "user": "U2",
            "text": "вопрос" if kind == "ordinary" else "<@U1> вопрос",
        }
        if "edit" in kind:
            event = {
                "type": "message",
                "channel": "C1",
                "subtype": "message_changed",
                "event_ts": ts,
                "message": event,
                "previous_message": {
                    "text": "<@U1> раньше" if kind == "edit-existing-mention" else "раньше"
                },
            }
        await process_event(
            db=db_session,
            client=CurrentSlack(event.get("message", event)),  # type: ignore[arg-type]
            connection=connection,
            payload={"event": event},
            from_history=kind.startswith("history"),
        )
        await db_session.commit()
        restored = await db_session.scalar(sa.select(Chat).where(Chat.user_id == current_user.id))
        assert (restored is not None) == restore
        marker = await db_session.get(
            ExpiredSlackThread, (current_user.id, "T1", "C1", "100.000001")
        )
        assert (marker is None) == restore
        if restored:
            assert not restored.hidden and restored.session_id is None
            contents = list(
                (
                    await db_session.scalars(
                        sa.select(ChatMessage.content).where(ChatMessage.chat_id == restored.id)
                    )
                ).all()
            )
            assert len(contents) >= 2

    async def test_owner_isolation(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        other = User(email="other-retention@example.com")
        db_session.add(other)
        await db_session.flush()
        markers = [
            ExpiredSlackThread(
                user_id=user.id,
                team_id="T1",
                channel_id="C1",
                thread_ts="100.000001",
                hidden_at=NOW - timedelta(days=40),
            )
            for user in [current_user, other]
        ]
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add_all([*markers, connection])
        await db_session.commit()
        await process_event(
            db=db_session,
            client=CurrentSlack({"ts": str(NOW.timestamp()), "user": "U2", "text": "<@U1> вопрос"}),  # type: ignore[arg-type]
            connection=connection,
            payload={
                "event": {
                    "type": "message",
                    "channel": "C1",
                    "channel_type": "channel",
                    "thread_ts": "100.000001",
                    "ts": str(NOW.timestamp()),
                    "user": "U2",
                    "text": "<@U1> вопрос",
                }
            },
        )
        await db_session.commit()
        assert (
            await db_session.get(ExpiredSlackThread, (other.id, "T1", "C1", "100.000001"))
            is not None
        )
        assert await db_session.scalar(sa.select(Chat.id).where(Chat.user_id == other.id)) is None

        assert (
            await db_session.scalar(sa.select(Chat.id).where(Chat.user_id == current_user.id))
            is not None
        )

    @pytest.mark.parametrize("newer", [True, False, None])
    async def test_current_mention_revision(
        self,
        db_session: AsyncSession,
        current_user: User,
        newer: bool | None,
    ) -> None:

        hidden_at = NOW - timedelta(days=40)
        message_ts = str((NOW - timedelta(days=50)).timestamp())
        edited_ts = str((NOW - timedelta(days=5)).timestamp())
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add_all(
            [
                connection,
                ExpiredSlackThread(
                    user_id=current_user.id,
                    team_id="T1",
                    channel_id="C1",
                    thread_ts=message_ts,
                    hidden_at=hidden_at,
                ),
            ]
        )
        await db_session.commit()

        class Slack(FakeSlack):
            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                if newer is None:
                    return []
                return [
                    {
                        "ts": message_ts,
                        "user": "U2",
                        "text": "Тег уже убран" if newer else "<@U1> вопрос",
                        "edited": {
                            "ts": str((NOW - timedelta(days=1)).timestamp()) if newer else edited_ts
                        },
                    }
                ]

        await process_event(
            db=db_session,
            client=cast(SlackClient, Slack()),
            connection=connection,
            payload={
                "event": {
                    "type": "message",
                    "subtype": "message_changed",
                    "channel": "C1",
                    "event_ts": edited_ts,
                    "previous_message": {"text": "Без тега"},
                    "message": {
                        "ts": message_ts,
                        "thread_ts": message_ts,
                        "text": "<@U1> вопрос",
                        "user": "U2",
                    },
                }
            },
        )
        await db_session.commit()
        restored = await db_session.scalar(sa.select(Chat).where(Chat.user_id == current_user.id))
        assert (restored is not None) == (newer is False)
        marker = await db_session.get(ExpiredSlackThread, (current_user.id, "T1", "C1", message_ts))
        assert (marker is None) == (newer is False)

    @pytest.mark.parametrize("mention_in_edit", [False, True])
    @pytest.mark.parametrize("keep_tag", [False, True])
    async def test_later_text_edit(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
        mention_in_edit: bool,
        keep_tag: bool,
    ) -> None:
        root = "100.000001"
        source_ts = str((NOW - timedelta(days=50 if mention_in_edit else 1)).timestamp())
        mention_ts = str((NOW - timedelta(days=1)).timestamp())
        edit_ts = str((NOW - timedelta(hours=12)).timestamp())
        original: dict[str, Any] = {
            "type": "message",
            "channel": "C1",
            "channel_type": "channel",
            "thread_ts": root,
            "ts": source_ts,
            "user": "U2",
            "text": "<@U1> вопрос",
        }
        current = {
            **original,
            "text": "<@U1> вопрос уточнён" if keep_tag else "Тег убран",
            "edited": {"ts": edit_ts},
        }
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add_all(
            [
                connection,
                ExpiredSlackThread(
                    user_id=current_user.id,
                    team_id="T1",
                    channel_id="C1",
                    thread_ts=root,
                    hidden_at=NOW - timedelta(days=40),
                ),
            ]
        )
        await db_session.commit()
        first = (
            {
                "type": "message",
                "channel": "C1",
                "subtype": "message_changed",
                "event_ts": mention_ts,
                "previous_message": {"text": "Без тега"},
                "message": original,
            }
            if mention_in_edit
            else original
        )
        later = {
            "type": "message",
            "channel": "C1",
            "subtype": "message_changed",
            "event_ts": edit_ts,
            "previous_message": original,
            "message": current,
        }
        client = cast(SlackClient, CurrentSlack(current))
        restored_ids = []
        for event, history in [(first, False), (later, False), (current, True)]:
            await process_event(
                db=db_session,
                client=client,
                connection=connection,
                payload={"event": event},
                from_history=history,
            )
            await db_session.commit()
            restored = await db_session.scalar(
                sa.select(Chat).where(Chat.user_id == current_user.id)
            )
            assert (restored is not None) == keep_tag
            if restored:
                restored_ids.append(restored.id)
                content = await db_session.scalar(
                    sa.select(ChatMessage.content).where(
                        ChatMessage.chat_id == restored.id,
                        ChatMessage.slack_ts == source_ts,
                    )
                )
                assert content == current["text"]
        assert len(set(restored_ids)) == int(keep_tag)
        marker = await db_session.get(ExpiredSlackThread, (current_user.id, "T1", "C1", root))
        assert (marker is None) == keep_tag


class TestHiddenTextRetention:
    async def test_snapshots_and_event_text_expire(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:

        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="ЛС",
            hidden=True,
            hidden_at=NOW,
            updated_at=NOW,
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(chat)
        await db_session.flush()
        db_session.add_all(
            [
                ChatMessage(
                    chat_id=chat.id,
                    author="U2",
                    content="Старый текст",
                    slack_ts="1.0",
                    created_at=NOW - timedelta(days=20),
                ),
                ChatMessage(
                    chat_id=chat.id,
                    author="LLM",
                    content="Свежий ответ",
                    local_prompt="Подведи итог",
                    rendered_prompt="История: Старый текст",
                    received_at=NOW - timedelta(days=1),
                ),
            ]
        )
        for key, status, channel, ts in [
            ("old-done", "done", "D1", NOW - timedelta(days=20)),
            ("old-failed", "failed", "D1", NOW - timedelta(days=20)),
            ("pending", "queued", "D1", NOW - timedelta(days=20)),
            ("processing", "processing", "D1", NOW - timedelta(days=20)),
            ("other-channel", "done", "D2", NOW - timedelta(days=20)),
            ("recent", "done", "D1", NOW - timedelta(days=1)),
        ]:
            db_session.add(
                SlackEvent(
                    event_id=key,
                    team_id="T1",
                    user_id=current_user.id,
                    status=status,
                    created_at=NOW,
                    error="Старый текст",
                    payload={
                        "event": {
                            "channel": channel,
                            "ts": str(ts.timestamp()),
                            "text": "Старый текст",
                        }
                    },
                )
            )
        for key, event_body in {
            "old-edit": {
                "channel": "D1",
                "ts": str(NOW.timestamp()),
                "message": {
                    "ts": str((NOW - timedelta(days=20)).timestamp()),
                    "text": "Старый текст",
                },
            },
            "old-delete": {
                "channel": "D1",
                "ts": str(NOW.timestamp()),
                "deleted_ts": str((NOW - timedelta(days=20)).timestamp()),
                "previous_message": {"text": "Старый текст"},
            },
        }.items():
            db_session.add(
                SlackEvent(
                    event_id=key,
                    team_id="T1",
                    user_id=current_user.id,
                    status="done",
                    created_at=NOW,
                    payload={"event": event_body},
                )
            )
        await db_session.commit()
        await chat_retention.purge_old_chats(db_session, now=NOW)
        recent = await db_session.scalar(
            sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id)
        )
        assert (
            recent is not None
            and recent.content == "Свежий ответ"
            and recent.rendered_prompt is None
        )
        for key in ["old-done", "old-failed", "old-edit", "old-delete"]:
            event = await db_session.get(SlackEvent, key)
            assert (
                event is not None
                and event.payload == {}
                and event.error is None
                and event.status == "done"
            )
        for key in ["pending", "processing", "other-channel", "recent"]:
            event = await db_session.get(SlackEvent, key)
            assert event is not None and event.payload

    async def test_only_owned_thread_events_expire(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:

        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Тред",
            hidden=True,
            hidden_at=NOW - timedelta(days=40),
            slack_team_id="T1",
            slack_channel_id="C1",
            slack_thread_ts="100.0",
        )
        other = User(email="retention-events-other@example.com")
        db_session.add_all([chat, other])
        await db_session.flush()
        db_session.add(ChatMessage(chat_id=chat.id, author="U2", content="Ответ", slack_ts="100.1"))
        events = {
            "root": {"channel": "C1", "ts": "100.0", "text": "Старое"},
            "reply": {"channel": "C1", "ts": "100.1", "thread_ts": "100.0", "text": "Старое"},
            "edit": {
                "channel": "C1",
                "message": {"ts": "100.1", "thread_ts": "100.0", "text": "Старое"},
            },
            "reaction": {"item": {"channel": "C1", "ts": "100.1"}},
            "other-thread": {
                "channel": "C1",
                "ts": "200.1",
                "thread_ts": "200.0",
                "text": "Оставить",
            },
            "other-owner": {"channel": "C1", "ts": "100.0", "text": "Оставить"},
            "pending": {"channel": "C1", "ts": "100.0", "text": "Оставить"},
        }
        for key, event in events.items():
            db_session.add(
                SlackEvent(
                    event_id=key,
                    team_id="T1",
                    user_id=other.id if key == "other-owner" else current_user.id,
                    status="queued" if key == "pending" else "done",
                    created_at=NOW,
                    payload={"event": event},
                )
            )
        await db_session.commit()
        assert await chat_retention.purge_old_chats(db_session, now=NOW) == (0, 1)
        for key in events:
            saved = await db_session.get(SlackEvent, key)
            assert saved is not None
            assert bool(saved.payload) == (key in {"other-thread", "other-owner", "pending"})
