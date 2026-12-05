"""Приём подписанных событий и синхронизация личных чатов."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage, SlackConnection, SlackEvent
from db.models.users import User
from services.slack_events import process_event
from services.slack_sync import _sync_contents
from tasks.slack import process_slack_event
from tests.slack_history_support import historic_slack_clock as historic_slack_clock


def signed(body: bytes, secret: str = "secret", timestamp: str | None = None) -> dict[str, str]:
    stamp = timestamp or str(int(time.time()))
    digest = hmac.new(
        secret.encode(), b"v0:" + stamp.encode() + b":" + body, hashlib.sha256
    ).hexdigest()
    return {"X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": f"v0={digest}"}


async def test_webhook_challenge_and_replay_rejection(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    body = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    response = await api_client.post("/slack/events", content=body, headers=signed(body))
    assert response.status_code == 200 and response.json() == {"challenge": "abc"}
    assert (
        await api_client.post("/slack/events", content=body, headers=signed(body, "wrong"))
    ).status_code == 401
    assert (
        await api_client.post("/slack/events", content=body, headers=signed(body, timestamp="1"))
    ).status_code == 401


async def test_event_dedup_and_unknown_workspace(
    api_client: AsyncClient,
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    calls: list[str] = []
    monkeypatch.setattr(process_slack_event, "delay", calls.append)
    db_session.add(SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1"))
    await db_session.commit()
    payload = {
        "type": "event_callback",
        "team_id": "T1",
        "event_id": "Ev1",
        "event": {"type": "message", "text": "secret"},
    }
    body = json.dumps(payload).encode()
    assert (
        await api_client.post("/slack/events", content=body, headers=signed(body))
    ).status_code == 200
    assert (
        await api_client.post("/slack/events", content=body, headers=signed(body))
    ).status_code == 200
    assert calls == ["Ev1"]
    assert await db_session.get(SlackEvent, "Ev1") is not None
    payload.update(team_id="T2", event_id="Ev2")
    body = json.dumps(payload).encode()
    assert (
        await api_client.post("/slack/events", content=body, headers=signed(body))
    ).status_code == 200
    assert await db_session.get(SlackEvent, "Ev2") is None


class FakeSlack:
    async def search_conversation(self, channel: str, *, after_date: str) -> list[dict[str, Any]]:
        return []

    async def messages(
        self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
    ) -> list[dict[str, Any]]:
        return [{"user": "U2", "ts": thread_ts or "100.000001", "text": "Исходное сообщение"}]

    async def download(self, url: str) -> bytes:
        return b"attachment"


async def test_repeated_event_does_not_refresh_chat_activity(
    db_session: AsyncSession, current_user: User
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()
    event = {
        "event": {
            "type": "message",
            "channel": "D1",
            "channel_type": "im",
            "user": "U2",
            "ts": "100.000001",
            "text": "Привет",
        }
    }
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    chat = await db_session.scalar(sa.select(Chat).where(Chat.user_id == current_user.id))
    assert chat is not None
    old_activity = chat.updated_at
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    await db_session.refresh(chat)
    assert chat.updated_at == old_activity


async def test_expired_attachment_is_not_downloaded_again_during_sync(
    db_session: AsyncSession, current_user: User
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="DM",
        slack_team_id="T1",
        slack_channel_id="D1",
        slack_thread_ts="",
    )
    db_session.add_all([connection, chat])
    db_session.add(
        ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="file",
            slack_ts="100.000001",
            attachments=[
                {
                    "id": "F1",
                    "name": "a.txt",
                    "path": "slack/F1.txt",
                    "status": "expired",
                    "error": "Срок хранения файла истёк",
                }
            ],
        )
    )
    await db_session.commit()

    class NoDownload(FakeSlack):
        async def download(self, url: str) -> bytes:
            raise AssertionError("Просроченный файл не должен загружаться повторно")

    event = {
        "event": {
            "type": "message",
            "channel": "D1",
            "channel_type": "im",
            "user": "U2",
            "ts": "100.000001",
            "text": "file",
            "files": [{"id": "F1", "name": "a.txt", "url_private": "https://files.slack.com/a"}],
        }
    }
    await process_event(db=db_session, client=NoDownload(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    message = await db_session.scalar(sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id))
    assert message is not None and message.attachments[0]["status"] == "expired"


async def test_group_dm_edit_without_channel_type_updates_existing_chat(
    db_session: AsyncSession, current_user: User
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Групповая переписка",
        slack_team_id="T1",
        slack_channel_id="G1",
        slack_thread_ts="",
        slack_channel_type="mpim",
    )
    db_session.add_all([connection, chat])
    db_session.add(ChatMessage(chat_id=chat.id, author="U2", content="До", slack_ts="100.000001"))
    await db_session.commit()
    event = {
        "event": {
            "type": "message",
            "subtype": "message_changed",
            "channel": "G1",
            "event_ts": "101.000001",
            "message": {"user": "U2", "ts": "100.000001", "text": "После"},
        }
    }
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    message = await db_session.scalar(sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id))
    assert message is not None and message.content == "После"


async def test_deleted_message_updates_chat_activity_only_once(
    db_session: AsyncSession, current_user: User
) -> None:
    old = datetime.now(UTC) - timedelta(days=200)
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="ЛС",
        slack_team_id="T1",
        slack_channel_id="D1",
        slack_thread_ts="",
        updated_at=old,
    )
    db_session.add_all([connection, chat])
    db_session.add(ChatMessage(chat_id=chat.id, author="U2", content="До", slack_ts="100.000001"))
    await db_session.commit()
    event = {
        "event": {
            "type": "message",
            "subtype": "message_deleted",
            "channel": "D1",
            "event_ts": "101.000001",
            "deleted_ts": "100.000001",
        }
    }
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    await db_session.refresh(chat)
    assert chat.updated_at > old
    last_activity = chat.updated_at
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    await db_session.refresh(chat)
    assert chat.updated_at == last_activity


@pytest.mark.parametrize(
    ("channel", "channel_type", "text", "thread"),
    [
        ("D1", "im", "Личное сообщение", ""),
        ("G1", "mpim", "Групповое сообщение", ""),
        ("C1", "channel", "Вопрос <@U1>", "100.000001"),
        ("G2", "group", "Вопрос <@U1>", "100.000001"),
    ],
)
async def test_channel_types_create_expected_chat(
    channel: str,
    channel_type: str,
    text: str,
    thread: str,
    db_session: AsyncSession,
    current_user: User,
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()
    event = {
        "event": {
            "type": "message",
            "channel": channel,
            "channel_type": channel_type,
            "user": "U2",
            "ts": "100.000001",
            "text": text,
        }
    }
    await process_event(db=db_session, client=FakeSlack(), connection=connection, payload=event)  # type: ignore[arg-type]
    await db_session.commit()
    chat = await db_session.scalar(sa.select(Chat).where(Chat.slack_channel_id == channel))
    assert chat is not None and chat.slack_thread_ts == thread


async def test_mention_creates_thread_and_later_reply_syncs(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()
    client = FakeSlack()
    unrelated = {
        "event": {
            "type": "message",
            "channel": "C1",
            "user": "U2",
            "ts": "100.000002",
            "text": "Другое",
        }
    }
    await process_event(db=db_session, client=client, connection=connection, payload=unrelated)  # type: ignore[arg-type]
    assert await db_session.scalar(sa.select(sa.func.count(Chat.id))) == 0
    mention = {
        "event": {
            "type": "message",
            "channel": "C1",
            "user": "U2",
            "ts": "100.000003",
            "thread_ts": "100.000001",
            "text": "<@U1> проверь",
            "files": [{"id": "F1", "name": "file.txt", "url_private": "https://files.slack.com/a"}],
        }
    }
    await process_event(db=db_session, client=client, connection=connection, payload=mention)  # type: ignore[arg-type]
    await db_session.commit()
    chat = await db_session.scalar(sa.select(Chat))
    assert chat is not None and chat.slack_thread_ts == "100.000001"
    reply = {
        "event": {
            "type": "message",
            "channel": "C1",
            "user": "U2",
            "ts": "100.000004",
            "thread_ts": "100.000001",
            "text": "Ещё контекст",
        }
    }
    await process_event(db=db_session, client=client, connection=connection, payload=reply)  # type: ignore[arg-type]
    await process_event(db=db_session, client=client, connection=connection, payload=reply)  # type: ignore[arg-type]
    await db_session.commit()
    messages = (
        await db_session.scalars(sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id))
    ).all()
    assert len(messages) == 3
    attachment = next(
        message for message in messages if message.slack_ts == "100.000003"
    ).attachments[0]
    assert attachment["status"] == "available"
    assert (tmp_path / "chats" / str(chat.id) / attachment["path"]).read_bytes() == b"attachment"


class TestMessageSubtypes:
    @pytest.mark.parametrize("subtype", ["bot_message", "thread_broadcast"])
    async def test_imports_and_deduplicates(
        self, db_session: AsyncSession, current_user: User, subtype: str
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        event = {
            "type": "message",
            "subtype": subtype,
            "channel": "D1" if subtype == "bot_message" else "C1",
            "channel_type": "im" if subtype == "bot_message" else "channel",
            "thread_ts": "100.000001",
            "ts": "100.000002",
            "text": "<@U1> Содержательное сообщение",
            **({"bot_id": "B1"} if subtype == "bot_message" else {"user": "U2"}),
        }
        for _ in range(2):
            await process_event(
                db=db_session,
                client=FakeSlack(),  # type: ignore[arg-type]
                connection=connection,
                payload={"event": event},
            )
            await db_session.commit()
        chat = await db_session.scalar(sa.select(Chat).where(Chat.user_id == current_user.id))
        assert chat is not None
        rows = list(
            await db_session.scalars(
                sa.select(ChatMessage).where(
                    ChatMessage.chat_id == chat.id, ChatMessage.slack_ts == event["ts"]
                )
            )
        )
        assert len(rows) == 1
        assert rows[0].content == event["text"]
        assert rows[0].author == ("B1" if subtype == "bot_message" else "U2")

    async def test_sync_discovers_bot_dialog(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        event = {
            "type": "message",
            "subtype": "bot_message",
            "bot_id": "B1",
            "ts": "100.000002",
            "text": "Релиз завершён",
        }

        class BotSlack(FakeSlack):
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return [{"id": "D1"}]

            async def messages(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return [event]

            async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

        await _sync_contents(db_session, BotSlack(), connection, datetime.fromtimestamp(99, UTC))  # type: ignore[arg-type]
        await db_session.commit()
        chat = await db_session.scalar(sa.select(Chat).where(Chat.user_id == current_user.id))
        assert chat is not None
        row = await db_session.scalar(sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id))
        assert row is not None and row.content == event["text"] and row.author == "B1"
