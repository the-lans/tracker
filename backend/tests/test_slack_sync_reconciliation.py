"""Полнота единственного обхода ЛС: реакции и адресная сверка отсутствующих сообщений."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services.slack_events import MISSING_SLACK_CONTENT
from services.slack_sync import _sync_contents


class SnapshotSlack(SlackClient):
    def __init__(self, *, listed: bool = True) -> None:
        self.listed = listed
        self.history: list[dict[str, Any]] = []
        self.snapshots: dict[str, dict[str, Any] | SlackError] = {}
        self.checked: list[str] = []

    async def direct_conversations(self) -> list[dict[str, Any]]:
        return [{"id": "D1", "is_im": True}] if self.listed else []

    async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def search_conversation(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def messages(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return self.history

    async def call(
        self,
        method: str,
        data: Mapping[str, Any],
        *,
        sending: bool = False,
        form_post: bool = False,
    ) -> dict[str, Any]:
        assert method == "reactions.get" and data["channel"] == "D1"
        timestamp = data["timestamp"]
        self.checked.append(timestamp)
        snapshot = self.snapshots[timestamp]
        if isinstance(snapshot, SlackError):
            raise snapshot
        return {"type": "message", "channel": "D1", "message": snapshot}


@pytest_asyncio.fixture
async def saved_dialog(
    db_session: AsyncSession, current_user: User
) -> tuple[Chat, SlackConnection]:
    chat = Chat(
        user_id=current_user.id,
        title="ЛС",
        slack_team_id="T1",
        slack_channel_id="D1",
        slack_thread_ts="",
    )
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add_all([chat, connection])
    await db_session.commit()
    return chat, connection


class TestHistoryReconciliation:
    @pytest.mark.parametrize("listed", [False, True])
    async def test_reaction_updates(
        self, db_session: AsyncSession, saved_dialog: tuple[Chat, SlackConnection], listed: bool
    ) -> None:
        chat, connection = saved_dialog
        client = SnapshotSlack(listed=listed)
        timestamp = str((datetime.now(UTC) - timedelta(hours=1)).timestamp())
        client.history = [
            {
                "ts": timestamp,
                "user": "U2",
                "text": "Вопрос",
                "reactions": [{"name": "thumbsup", "count": 3}],
            }
        ]
        for reactions in [[{"name": "thumbsup", "count": 3}], []]:
            client.history[0]["reactions"] = reactions
            await _sync_contents(
                db_session, cast(SlackClient, client), connection, datetime.now(UTC)
            )
            row = await db_session.scalar(
                sa.select(ChatMessage)
                .where(ChatMessage.chat_id == chat.id)
                .execution_options(populate_existing=True)
            )
            assert row is not None and row.reactions == reactions
        assert client.checked == []

    async def test_initial_reactions(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        client = SnapshotSlack()
        client.history = [
            {
                "ts": str(datetime.now(UTC).timestamp()),
                "user": "U2",
                "text": "Первый вопрос",
                "reactions": [{"name": "wave", "count": 2}],
            }
        ]
        await _sync_contents(db_session, cast(SlackClient, client), connection, datetime.now(UTC))
        assert await db_session.scalar(sa.select(ChatMessage.reactions)) == [
            {"name": "wave", "count": 2}
        ]

    @pytest.mark.parametrize("listed", [False, True])
    async def test_missing_message(
        self, db_session: AsyncSession, saved_dialog: tuple[Chat, SlackConnection], listed: bool
    ) -> None:
        chat, connection = saved_dialog
        now = datetime.now(UTC)
        recent_ts = str((now - timedelta(hours=1)).timestamp())
        recent = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Удалено в Slack",
            slack_ts=recent_ts,
            created_at=now - timedelta(hours=1),
            reactions=[{"name": "wave", "count": 1}],
        )
        old = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Сохранённый архив",
            slack_ts="1.000001",
            created_at=now - timedelta(days=20),
        )
        db_session.add_all([recent, old])
        await db_session.commit()
        client = SnapshotSlack(listed=listed)
        client.snapshots[recent_ts] = SlackError("message_not_found")
        await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        await db_session.refresh(recent)
        await db_session.refresh(old)
        assert recent.deleted and recent.content == MISSING_SLACK_CONTENT and recent.reactions == []
        assert not old.deleted and old.content == "Сохранённый архив"
        assert client.checked == [recent_ts]
        # Если доступ вернулся, полный снимок восстанавливает сообщение.
        client.history = [
            {
                "ts": recent_ts,
                "user": "U2",
                "text": "Восстановлено",
                "reactions": [{"name": "wave", "count": 2}],
            }
        ]
        await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        await db_session.refresh(recent)
        assert not recent.deleted and recent.content == "Восстановлено"
        assert recent.reactions == [{"name": "wave", "count": 2}]

    async def test_reply_not_in_search(
        self, db_session: AsyncSession, saved_dialog: tuple[Chat, SlackConnection]
    ) -> None:
        chat, connection = saved_dialog
        now = datetime.now(UTC)
        timestamp = str((now - timedelta(hours=1)).timestamp())
        attachments = [
            {"id": "F1", "name": "image.png", "path": "slack/F1.png", "status": "available"}
        ]
        message = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Ответ в старом треде",
            slack_ts=timestamp,
            created_at=now - timedelta(hours=1),
            attachments=attachments,
        )
        db_session.add(message)
        await db_session.commit()
        client = SnapshotSlack()
        client.snapshots[timestamp] = {
            "ts": timestamp,
            "thread_ts": "1.000001",
            "reactions": [{"name": "wave", "count": 4}],
        }
        await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        await db_session.refresh(message)
        assert not message.deleted and message.content == "Ответ в старом треде"
        assert message.attachments == attachments and message.reactions == [
            {"name": "wave", "count": 4}
        ]

    @pytest.mark.parametrize(
        "code", ["internal_error", "channel_not_found", "missing_scope", "malformed"]
    )
    async def test_probe_errors(
        self, db_session: AsyncSession, saved_dialog: tuple[Chat, SlackConnection], code: str
    ) -> None:
        chat, connection = saved_dialog
        now = datetime.now(UTC)
        timestamp = str((now - timedelta(hours=1)).timestamp())
        message = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Исходный текст",
            slack_ts=timestamp,
            created_at=now - timedelta(hours=1),
        )
        db_session.add(message)
        await db_session.commit()
        client = SnapshotSlack()
        client.snapshots[timestamp] = (
            {"ts": "wrong"}
            if code == "malformed"
            else SlackError(code, transient=code == "internal_error")
        )
        if code == "missing_scope":
            with pytest.raises(SlackError):
                await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        else:
            result = await _sync_contents(db_session, cast(SlackClient, client), connection, now)
            assert result.skipped if code == "channel_not_found" else result.transient
        await db_session.refresh(message)
        assert not message.deleted and message.content == "Исходный текст"

    async def test_partial_history_retry(
        self, db_session: AsyncSession, saved_dialog: tuple[Chat, SlackConnection]
    ) -> None:
        chat, connection = saved_dialog
        now = datetime.now(UTC)
        timestamp = str((now - timedelta(hours=1)).timestamp())
        root = str((now - timedelta(hours=2)).timestamp())
        message = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Исходный ответ",
            slack_ts=timestamp,
            created_at=now - timedelta(hours=1),
        )
        db_session.add(message)
        await db_session.commit()

        class Slack(SnapshotSlack):
            async def messages(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                if kwargs.get("thread_ts"):
                    raise SlackError("thread_not_found")
                return [
                    {
                        "ts": root,
                        "user": "U2",
                        "text": "Корень",
                        "reply_count": 1,
                        "latest_reply": timestamp,
                    }
                ]

        client = Slack()
        client.snapshots[timestamp] = SlackError("internal_error", transient=True)
        result = await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        assert result.transient > 0
        await db_session.refresh(message)
        assert not message.deleted and message.content == "Исходный ответ"

    @pytest.mark.parametrize("files_present", [False, True])
    async def test_snapshot_edit(
        self,
        db_session: AsyncSession,
        saved_dialog: tuple[Chat, SlackConnection],
        files_present: bool,
    ) -> None:
        chat, connection = saved_dialog
        now = datetime.now(UTC)
        created = now - timedelta(days=10)
        timestamp = str(created.timestamp())
        revision = str(now.timestamp())
        attachments = [{"id": "F1", "name": "a.png", "status": "expired"}]
        message = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Старый ответ",
            slack_ts=timestamp,
            slack_revision=Decimal(timestamp),
            created_at=created,
            attachments=attachments,
        )
        db_session.add(message)
        await db_session.commit()
        client = SnapshotSlack()
        snapshot: dict[str, Any] = {
            "ts": timestamp,
            "user": "U2",
            "thread_ts": str((now - timedelta(days=30)).timestamp()),
            "text": "Исправленный ответ",
            "edited": {"ts": revision},
            "reactions": [{"name": "wave", "count": 1}],
        }
        if files_present:
            snapshot["files"] = []
        client.snapshots[timestamp] = snapshot
        await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        await db_session.refresh(message)
        assert message.content == "Исправленный ответ"
        assert message.slack_revision == Decimal(revision)
        assert message.author == "U2"
        assert message.attachments == ([] if files_present else attachments)
        assert message.reactions == [{"name": "wave", "count": 1}]
        # Повторный старый снимок не откатывает уже сохранённую правку.
        snapshot["text"] = "Старый ответ"
        snapshot["edited"] = {"ts": timestamp}
        await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        await db_session.refresh(message)
        assert message.content == "Исправленный ответ"
        assert message.slack_revision == Decimal(revision)
