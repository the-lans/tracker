"""Профили Slack, названия тредов и кеш в пределах владельца чата."""

import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError, SlackIdentity
from db.models.chats import Chat, ChatMessage, SlackConnection, SlackEvent, SlackMetadata
from db.models.users import User
from services.crypto import encrypt
from services.slack_metadata import refresh_chat_metadata
from services.slack_urls import slack_image_url
from tasks import slack
from tests.test_plan_mode import _non_closing_session_factory


class MetadataClient(SlackClient):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.name = "Анна Иванова"
        self.channel = "разработка"
        self.error = False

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
        identity = data.get("user") or data["channel"]
        self.calls.append((method, identity))
        if self.error:
            raise SlackError("missing_scope")
        if method == "users.info":
            return {
                "user": {
                    "id": identity,
                    "profile": {
                        "display_name": self.name if identity == "U2" else "Иван Петров",
                        "image_72": "https://avatars.slack-edge.com/avatar.png",
                    },
                }
            }
        return {"channel": {"id": identity, "name": self.channel, "user": "U2"}}


async def make_chats(db: AsyncSession, user: User) -> tuple[SlackConnection, Chat, Chat]:
    connection = SlackConnection(user_id=user.id, team_id="T1", slack_user_id="U1")
    direct = Chat(
        id=uuid.uuid4(),
        user_id=user.id,
        title="Slack D1: старый текст",
        slack_team_id="T1",
        slack_channel_id="D1",
        slack_thread_ts="",
        slack_channel_type="im",
    )
    thread = Chat(
        id=uuid.uuid4(),
        user_id=user.id,
        title="Slack C1: ответ на тред",
        slack_team_id="T1",
        slack_channel_id="C1",
        slack_thread_ts="100.000001",
    )
    db.add_all([connection, direct, thread])
    await db.flush()
    db.add_all(
        [
            ChatMessage(chat_id=direct.id, author="U2", content="Привет!", slack_ts="101.000001"),
            ChatMessage(
                chat_id=thread.id,
                author="U2",
                content="<@U1> Проверка релиза",
                slack_ts="100.000001",
            ),
            ChatMessage(
                chat_id=thread.id, author="U1", content="Последующий ответ", slack_ts="102.000001"
            ),
        ]
    )
    await db.commit()
    return connection, direct, thread


async def test_names_avatars_and_root_title_are_cached(
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
) -> None:
    connection, direct, thread = await make_chats(db_session, current_user)
    activity = thread.updated_at
    client = MetadataClient()
    await refresh_chat_metadata(db_session, client, connection=connection)
    await db_session.commit()
    await db_session.refresh(direct)
    await db_session.refresh(thread)
    assert direct.title == "Анна Иванова"
    assert thread.title == "#разработка: Иван Петров Проверка релиза"
    assert thread.updated_at == activity
    calls = len(client.calls)
    await refresh_chat_metadata(db_session, client, connection=connection)
    assert len(client.calls) == calls
    response = await authed_client.get(f"/chats/{direct.id}/messages")
    assert response.status_code == 200
    message = response.json()[0]
    assert message["author"] == "U2" and message["author_name"] == "Анна Иванова"
    assert message["author_avatar_url"] == "https://avatars.slack-edge.com/avatar.png"


async def test_expired_profiles_refresh_and_errors_preserve_known_names(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    connection, direct, _ = await make_chats(db_session, current_user)
    client = MetadataClient()
    await refresh_chat_metadata(db_session, client, connection=connection)
    profile = await db_session.get(SlackMetadata, (current_user.id, "T1", "user", "U2"))
    assert profile is not None
    profile.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    client.name = "Новое имя"
    await refresh_chat_metadata(db_session, client, connection=connection)
    await db_session.refresh(direct)
    assert direct.title == "Новое имя"
    profile.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    client.error = True
    await refresh_chat_metadata(db_session, client, connection=connection)
    assert profile.name == "Новое имя"
    count = len(client.calls)
    await refresh_chat_metadata(db_session, client, connection=connection)
    assert len(client.calls) == count


async def test_unavailable_profiles_do_not_break_messages(
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
) -> None:
    connection, direct, _ = await make_chats(db_session, current_user)
    client = MetadataClient()
    client.error = True
    await refresh_chat_metadata(db_session, client, connection=connection)
    await db_session.commit()
    message = (await authed_client.get(f"/chats/{direct.id}/messages")).json()[0]
    assert message["author"] == "U2" and message["author_name"] is None
    await db_session.refresh(direct)
    assert direct.title == "D1"


async def test_profiles_from_another_owner_or_workspace_are_not_returned(
    db_session: AsyncSession,
    current_user: User,
    admin_user: User,
    authed_client: AsyncClient,
) -> None:
    _, direct, _ = await make_chats(db_session, current_user)
    for owner, team in [(admin_user.id, "T1"), (current_user.id, "T_OTHER")]:
        db_session.add(
            SlackMetadata(
                user_id=owner,
                team_id=team,
                kind="user",
                slack_id="U2",
                name="Чужое имя",
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
    await db_session.commit()
    message = (await authed_client.get(f"/chats/{direct.id}/messages")).json()[0]
    assert message["author_name"] is None and message["author_avatar_url"] is None
    assert (await authed_client.get(f"/chats/{direct.id}/mention-users")).json() == []


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://avatars.slack-edge.com/avatar.png", True),
        ("https://secure.gravatar.com/avatar/1", True),
        ("https://evil.example/avatar.png", False),
        ("https://slack-edge.com.evil.example/avatar.png", False),
        ("https://secret@avatars.slack-edge.com/a", False),
        ("http://avatars.slack-edge.com/a", False),
        ("javascript:alert(1)", False),
    ],
)
def test_avatar_origin_is_restricted(url: str, expected: bool) -> None:
    assert bool(slack_image_url(url)) == expected


async def test_event_worker_enriches_message_and_thread_name(
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    item = {
        "type": "message",
        "channel": "C1",
        "user": "U1",
        "ts": "100.000001",
        "text": "<@U1> Проверка релиза",
    }
    db_session.add(
        SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            token_encrypted=encrypt("own-token"),
        )
    )
    db_session.add(
        SlackEvent(
            event_id="new-thread", team_id="T1", user_id=current_user.id, payload={"event": item}
        )
    )
    await db_session.commit()

    class Client(MetadataClient):
        async def search_conversation(
            self, channel: str, *, after_date: str, mention_user_id: str | None = None
        ) -> list[dict[str, Any]]:
            return []

        async def identity(self) -> SlackIdentity:
            return SlackIdentity(team_id="T1", user_id="U1")

        async def messages(
            self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
        ) -> list[dict[str, Any]]:
            return [item]

    @asynccontextmanager
    async def open_client(token: str):  # type: ignore[no-untyped-def]
        assert token == "own-token"
        yield Client()

    monkeypatch.setattr(slack, "async_session_factory", _non_closing_session_factory(db_session))
    monkeypatch.setattr(slack, "open_slack_client", open_client)
    await slack._process("new-thread")

    thread = await db_session.scalar(sa.select(Chat).where(Chat.user_id == current_user.id))
    assert thread is not None and thread.title == "#разработка: Иван Петров Проверка релиза"
    profile = await db_session.get(SlackMetadata, (current_user.id, "T1", "user", "U1"))
    assert profile is not None and profile.name == "Иван Петров"


async def test_mentions_and_own_profile_are_readable(
    db_session: AsyncSession, current_user: User, authed_client: AsyncClient
) -> None:
    connection, direct, _ = await make_chats(db_session, current_user)
    db_session.add(
        ChatMessage(
            chat_id=direct.id,
            author="U2",
            content="<@U1> и <@U3|old>, привет",
            slack_ts="103.000001",
        )
    )
    await db_session.flush()
    await refresh_chat_metadata(db_session, MetadataClient(), connection=connection)
    await db_session.commit()
    messages = (await authed_client.get(f"/chats/{direct.id}/messages")).json()
    message = next(item for item in messages if item["content"].endswith(", привет"))
    assert message["content"] == "@Иван Петров и @Иван Петров, привет"
    mentions = [part for part in message["content_parts"] if part["user_id"]]
    assert [(part["user_id"], part["is_self"]) for part in mentions] == [
        ("U1", True),
        ("U3", False),
    ]
    profile = (await authed_client.get("/profile/slack")).json()
    candidates = (await authed_client.get(f"/chats/{direct.id}/mention-users")).json()
    assert {item["user_id"] for item in candidates} == {"U1", "U2", "U3"}
    assert profile["display_name"] == "Иван Петров"
    assert profile["avatar_url"] == "https://avatars.slack-edge.com/avatar.png"


class TestChatTitleLength:
    async def test_direct_and_thread(self, db_session: AsyncSession, current_user: User) -> None:
        connection, direct, thread = await make_chats(db_session, current_user)
        content = "Длинная тема " + "я" * 400
        root = await db_session.scalar(
            sa.select(ChatMessage).where(
                ChatMessage.chat_id == thread.id, ChatMessage.slack_ts == thread.slack_thread_ts
            )
        )
        assert root is not None
        root.content = content
        await db_session.commit()
        client = MetadataClient()
        client.name = "я" * 200
        await refresh_chat_metadata(db_session, cast(SlackClient, client), connection=connection)
        await db_session.commit()
        await db_session.refresh(direct)
        await db_session.refresh(thread)
        assert direct.title == "я" * 162 + "..."
        assert thread.title == ("#разработка: " + content)[:162] + "..."
        await db_session.refresh(root)
        assert root.content == content
