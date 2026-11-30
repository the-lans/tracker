"""Восстановление синхронизации Slack после ошибки."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services import slack_sync
from tests.test_plan_mode import _non_closing_session_factory


async def test_failed_sync_releases_claim_and_preserves_cursor(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()
    await db_session.refresh(connection)
    cursor = connection.last_sync_at
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    monkeypatch.setattr(
        slack_sync, "async_session_factory", _non_closing_session_factory(db_session)
    )

    with pytest.raises(RuntimeError, match="Токен Slack не настроен"):
        await slack_sync.sync_connection(current_user.id)

    await db_session.refresh(connection)
    assert connection.sync_started_at is None
    assert connection.last_sync_at == cursor
    assert connection.sync_error == "Токен Slack не настроен"


async def test_sync_recovers_direct_messages_mentions_and_thread_edits(
    db_session: AsyncSession, current_user: User
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()

    class Slack:
        edited = False
        missing = False

        async def direct_conversations(self) -> list[dict[str, Any]]:
            return [{"id": "D1", "is_im": True}]

        async def search_mentions(self, user_id: str, *, after_date: str) -> list[dict[str, Any]]:
            return [
                {"channel": {"id": "C1"}, "user": "U2", "ts": "100.000001", "text": "<@U1> вопрос"}
            ]

        async def messages(
            self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
        ) -> list[dict[str, Any]]:
            if channel == "D1":
                return [{"ts": "101.000001", "user": "U2", "text": "Личное"}]
            result: list[dict[str, Any]] = [
                {"ts": "100.000001", "user": "U2", "text": "<@U1> вопрос"},
                {
                    "ts": "100.000002",
                    "user": "U3",
                    "thread_ts": "100.000001",
                    "text": "Исправлено" if self.edited else "Ответ",
                },
            ]
            if self.edited:
                result[1]["edited"] = {"ts": "103.000001"}
            if self.missing:
                return result[:1]
            return result

    client = Slack()
    since = datetime.fromtimestamp(0, UTC)
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    chats = list((await db_session.scalars(sa.select(Chat))).all())
    assert {chat.slack_channel_id for chat in chats} == {"D1", "C1"}
    client.edited = True
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    reply = await db_session.scalar(
        sa.select(ChatMessage).where(ChatMessage.slack_ts == "100.000002")
    )
    assert reply is not None and reply.content == "Исправлено"
    client.missing = True
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    await db_session.refresh(reply)
    assert reply.deleted and reply.content == "Сообщение недоступно в Slack"
    client.missing = False
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    await db_session.refresh(reply)
    assert not reply.deleted and reply.content == "Исправлено"
