"""Каталог emoji Slack: алиасы, кеш, обновления и личные границы."""

from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError, SlackIdentity
from db.models.chats import Chat, ChatMessage, SlackConnection, SlackEvent, SlackMetadata
from db.models.users import User
from services.slack_emoji import refresh_emoji_catalog, resolve_custom_emoji
from tasks import slack
from tests.test_plan_mode import _non_closing_session_factory

URL = "https://emoji.slack-edge.com/T1/release_ready/example.png"


class Client(SlackClient):
    def __init__(self) -> None:
        self.catalog: dict[str, str] = {
            "release_ready": URL,
            "ready": "alias:release_ready",
            "approval": "alias:thumbsup",
        }
        self.calls = 0
        self.fail = False

    async def call(
        self,
        method: str,
        data: Mapping[str, Any],
        *,
        sending: bool = False,
        form_post: bool = False,
    ) -> dict[str, Any]:
        assert method == "emoji.list"
        self.calls += 1
        if self.fail:
            raise SlackError("missing_scope")
        return {"emoji": self.catalog}

    async def identity(self) -> SlackIdentity:
        return SlackIdentity(team_id="T1", user_id="U1")


async def connection(db: AsyncSession, user: User) -> SlackConnection:
    value = SlackConnection(user_id=user.id, team_id="T1", slack_user_id="U1")
    db.add(value)
    await db.commit()
    return value


@pytest.mark.parametrize(
    "name,expected",
    [
        ("release_ready", (URL, None)),
        ("chain", (URL, None)),
        ("approval", (None, "thumbsup")),
        ("cycle_a", (None, None)),
        ("unsafe", (None, None)),
    ],
)
def test_resolves_aliases_and_rejects_cycles_and_foreign_urls(
    name: str, expected: tuple[str | None, str | None]
) -> None:
    catalog = {
        "release_ready": URL,
        "chain": "alias:ready",
        "ready": "alias:release_ready",
        "approval": "alias:thumbsup",
        "cycle_a": "alias:cycle_b",
        "cycle_b": "alias:cycle_a",
        "unsafe": "https://evil.example/emoji.png",
    }
    assert resolve_custom_emoji(catalog, name) == expected


async def test_catalog_is_cached_and_custom_reactions_are_enriched(
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
) -> None:
    own = await connection(db_session, current_user)
    client = Client()
    for _ in range(2):
        await refresh_emoji_catalog(db_session, client, connection=own)
    assert client.calls == 1
    chat = Chat(user_id=current_user.id, title="Чат", slack_team_id="T1")
    db_session.add(chat)
    await db_session.flush()
    db_session.add(
        ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Готово",
            reactions=[{"name": "ready", "count": 2}, {"name": "approval", "count": 1}],
        )
    )
    await db_session.commit()
    reactions = (await authed_client.get(f"/chats/{chat.id}/messages")).json()[0]["reactions"]
    assert reactions[0]["image_url"] == URL
    assert reactions[1]["image_url"] is None and reactions[1]["emoji_name"] == "thumbsup"


async def test_failed_refresh_preserves_catalog_and_success_removes_deleted_names(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    own = await connection(db_session, current_user)
    client = Client()
    await refresh_emoji_catalog(db_session, client, connection=own)
    client.fail = True
    await refresh_emoji_catalog(db_session, client, connection=own, force=True)
    await refresh_emoji_catalog(db_session, client, connection=own)
    assert client.calls == 2
    cached = await db_session.get(SlackMetadata, (current_user.id, "T1", "emoji", "release_ready"))
    assert cached is not None and cached.avatar_url == URL
    client.fail = False
    client.catalog = {}
    await refresh_emoji_catalog(db_session, client, connection=own, force=True)
    assert (
        await db_session.get(
            SlackMetadata, (current_user.id, "T1", "emoji", "release_ready"), populate_existing=True
        )
        is None
    )


async def test_another_owners_catalog_is_not_used(
    db_session: AsyncSession,
    current_user: User,
    admin_user: User,
    authed_client: AsyncClient,
) -> None:
    db_session.add(
        SlackMetadata(
            user_id=admin_user.id,
            team_id="T1",
            kind="emoji",
            slack_id="release_ready",
            avatar_url=URL,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    chat = Chat(user_id=current_user.id, title="Чат", slack_team_id="T1")
    db_session.add(chat)
    await db_session.flush()
    db_session.add(
        ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Готово",
            reactions=[{"name": "release_ready", "count": 1}],
        )
    )
    await db_session.commit()
    reactions = (await authed_client.get(f"/chats/{chat.id}/messages")).json()[0]["reactions"]
    assert reactions[0]["image_url"] is None


async def test_emoji_changed_event_refreshes_fresh_catalog(
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = await connection(db_session, current_user)
    client = Client()
    await refresh_emoji_catalog(db_session, client, connection=own)
    client.catalog = {"new_emoji": URL}
    db_session.add(
        SlackEvent(
            event_id="emoji-update",
            user_id=current_user.id,
            team_id="T1",
            payload={"event": {"type": "emoji_changed", "subtype": "add"}},
        )
    )
    await db_session.commit()

    @asynccontextmanager
    async def open_client(token: str):  # type: ignore[no-untyped-def]
        yield client

    monkeypatch.setenv("SLACK_USER_TOKEN", "test")
    monkeypatch.setattr(slack, "async_session_factory", _non_closing_session_factory(db_session))
    monkeypatch.setattr(slack, "open_slack_client", open_client)
    await slack._process("emoji-update")
    assert client.calls == 2
    assert (
        await db_session.get(SlackMetadata, (current_user.id, "T1", "emoji", "new_emoji"))
        is not None
    )
