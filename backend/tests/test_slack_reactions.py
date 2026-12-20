"""Реакции из Slack: снимки, повторы событий и изоляция владельцев."""

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services.slack_events import _save_message, process_event
from services.slack_reactions import normalize_reactions
from services.slack_sync import _sync_contents
from tests.slack_history_support import historic_slack_clock as historic_slack_clock


class Slack(SlackClient):
    async def search_conversation(
        self, channel: str, *, after_date: str, mention_user_id: str | None = None
    ) -> list[dict[str, Any]]:
        return []

    def __init__(self) -> None:
        self.reactions: list[dict[str, Any]] = [{"name": "thumbsup", "count": 3, "users": ["U2"]}]
        self.calls: list[str] = []

    async def call(
        self,
        method: str,
        data: Mapping[str, Any],
        *,
        sending: bool = False,
        form_post: bool = False,
    ) -> dict[str, Any]:
        if method == "emoji.list":
            return {"emoji": {}}
        self.calls.append(method)
        assert method == "reactions.get"
        return {
            "type": "message",
            "channel": data["channel"],
            "message": {
                "ts": data["timestamp"],
                "reactions": self.reactions,
            },
        }

    async def messages(self, channel: str, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"ts": "100.000001", "user": "U2", "text": "Вопрос", "reactions": self.reactions}]

    async def direct_conversations(self) -> list[dict[str, Any]]:
        return []

    async def search_mentions(self, user_id: str, *, after_date: str) -> list[dict[str, Any]]:
        return []


async def make_chat(db: AsyncSession, user: User) -> tuple[Chat, ChatMessage, SlackConnection]:
    chat = Chat(
        id=uuid.uuid4(),
        user_id=user.id,
        title="Диалог",
        slack_team_id="T1",
        slack_channel_id="D1",
        slack_thread_ts="",
    )
    connection = SlackConnection(user_id=user.id, team_id="T1", slack_user_id="U1")
    db.add_all([chat, connection])
    await db.flush()
    message = ChatMessage(
        chat_id=chat.id, slack_ts="100.000001", author="U2", content="Вопрос", reactions=[]
    )
    db.add(message)
    await db.commit()
    return chat, message, connection


@pytest.mark.parametrize("event_type", ["reaction_added", "reaction_removed"])
async def test_events_read_current_snapshot_instead_of_incrementing(
    event_type: str,
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
) -> None:
    chat, message, connection = await make_chat(db_session, current_user)
    client = Slack()
    event = {
        "type": event_type,
        "reaction": "thumbsup",
        "user": "U2",
        "item": {"type": "message", "channel": "D1", "ts": "100.000001"},
    }
    for _ in range(2):
        await process_event(
            db=db_session,
            client=client,
            connection=connection,
            payload={"event": event},
        )
        await db_session.commit()
    await db_session.refresh(message)
    assert message.reactions == [{"name": "thumbsup", "count": 3}]
    response = await authed_client.get(f"/chats/{chat.id}/messages")
    assert response.json()[0]["reactions"][0]["name"] == "thumbsup"
    assert response.json()[0]["reactions"][0]["count"] == 3
    client.reactions = []
    # Даже задержавшееся событие added должно прочитать текущее пустое состояние.
    await process_event(
        db=db_session,
        client=client,
        connection=connection,
        payload={"event": event},
    )
    await db_session.refresh(message)
    assert message.reactions == [] and client.calls == ["reactions.get"] * 3


async def test_history_recovers_missed_reactions_and_partial_events_do_not_clear_them(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    chat, message, connection = await make_chat(db_session, current_user)
    client = Slack()
    await _sync_contents(db_session, client, connection, datetime.fromtimestamp(0, UTC))
    await db_session.refresh(message)
    assert message.reactions == [{"name": "thumbsup", "count": 3}]
    await _save_message(
        db=db_session,
        client=client,
        chat=chat,
        item={"ts": "100.000001", "user": "U2", "text": "Вопрос"},
    )
    await db_session.refresh(message)
    assert message.reactions == [{"name": "thumbsup", "count": 3}]
    client.reactions = []
    await _sync_contents(db_session, client, connection, datetime.fromtimestamp(0, UTC))
    await db_session.refresh(message)
    assert message.reactions == []


async def test_reaction_event_does_not_change_another_owners_message(
    db_session: AsyncSession,
    current_user: User,
    admin_user: User,
) -> None:
    _, own, connection = await make_chat(db_session, current_user)
    _, other, _ = await make_chat(db_session, admin_user)
    client = Slack()
    event = {
        "type": "reaction_added",
        "item": {"type": "message", "channel": "D1", "ts": "100.000001"},
    }
    await process_event(
        db=db_session,
        client=client,
        connection=connection,
        payload={"event": event},
    )
    await db_session.refresh(own)
    await db_session.refresh(other)
    assert own.reactions == [{"name": "thumbsup", "count": 3}] and other.reactions == []


async def test_unknown_message_does_not_create_chat_or_call_slack(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    client = Slack()
    await process_event(
        db=db_session,
        client=client,
        connection=connection,
        payload={
            "event": {
                "type": "reaction_added",
                "item": {"type": "message", "channel": "D1", "ts": "999.000001"},
            }
        },
    )
    assert client.calls == []


def test_counts_are_authoritative_and_incomplete_user_lists_are_ignored() -> None:
    assert normalize_reactions(
        [
            {"name": "thumbsup::skin-tone-3", "count": 15, "users": ["U1"]},
            {"name": "custom_emoji", "count": 2},
            {"name": "zero", "count": 0},
            {"name": "bool", "count": True},
            {"name": "invalid name", "count": 4},
        ]
    ) == [{"name": "custom_emoji", "count": 2}, {"name": "thumbsup::skin-tone-3", "count": 15}]
