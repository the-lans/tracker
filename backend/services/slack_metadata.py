"""Человекочитаемые имена Slack; ошибки профилей не прерывают доставку сообщений."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.slack import SlackClient, SlackError
from db.models.chats import Chat, ChatMessage, SlackConnection, SlackMetadata
from services.chat_titles import short_chat_title
from services.slack_emoji import refresh_emoji_catalog
from services.slack_urls import slack_image_url

logger = get_logger("slack_metadata")

_CACHE_TTL = timedelta(days=1)
_RETRY_TTL = timedelta(minutes=5)
_LOOKUP_TIMEOUT = 5
_USER_ID = re.compile(r"^[UW][A-Z0-9]{1,127}$")
_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")


def _name(*values: object) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:200]
    return None


async def lookup_metadata(
    db: AsyncSession,
    client: SlackClient,
    *,
    connection: SlackConnection,
    kind: Literal["user", "conversation"],
    slack_id: str,
) -> SlackMetadata:
    key = (connection.user_id, connection.team_id, kind, slack_id)
    cached = await db.get(SlackMetadata, key)
    now = datetime.now(UTC)
    if cached and cached.expires_at > now:
        return cached
    name = cached.name if cached else None
    photo = cached.avatar_url if cached else None
    peer = cached.peer_id if cached else None
    expires = now + _CACHE_TTL
    try:
        async with asyncio.timeout(_LOOKUP_TIMEOUT):
            if kind == "user":
                result = await client.call("users.info", {"user": slack_id})
                user = result.get("user")
                if not isinstance(user, dict) or user.get("id") != slack_id:
                    raise SlackError("некорректный профиль пользователя")
                profile = user.get("profile")
                profile = profile if isinstance(profile, dict) else {}
                name = _name(
                    profile.get("display_name"),
                    profile.get("real_name"),
                    user.get("real_name"),
                    user.get("name"),
                )
                photo = slack_image_url(profile.get("image_72")) or slack_image_url(
                    profile.get("image_48")
                )
            else:
                result = await client.call("conversations.info", {"channel": slack_id})
                channel = result.get("channel")
                if not isinstance(channel, dict) or channel.get("id") != slack_id:
                    raise SlackError("некорректный профиль диалога")
                name = _name(channel.get("name"))
                peer_value = channel.get("user")
                peer = (
                    peer_value
                    if isinstance(peer_value, str) and _USER_ID.fullmatch(peer_value)
                    else None
                )
    except (SlackError, TimeoutError) as exc:
        logger.warning(
            "slack_cache_refresh_failed",
            user_id=str(connection.user_id),
            error_type=type(exc).__name__,
            slack_code=exc.slack_code if isinstance(exc, SlackError) else None,
        )
        expires = now + _RETRY_TTL
    await db.execute(
        insert(SlackMetadata)
        .values(
            user_id=connection.user_id,
            team_id=connection.team_id,
            kind=kind,
            slack_id=slack_id,
            name=name,
            avatar_url=photo,
            peer_id=peer,
            expires_at=expires,
        )
        .on_conflict_do_update(
            index_elements=[
                SlackMetadata.user_id,
                SlackMetadata.team_id,
                SlackMetadata.kind,
                SlackMetadata.slack_id,
            ],
            set_={"name": name, "avatar_url": photo, "peer_id": peer, "expires_at": expires},
        )
    )
    result_row = await db.get(SlackMetadata, key, populate_existing=True)
    assert result_row is not None
    return result_row


def mentioned_user_ids(text: str) -> set[str]:
    return set(_MENTION.findall(text))


def display_mentions(text: str, profiles: dict[str, SlackMetadata]) -> str:
    def replace(match: re.Match[str]) -> str:
        profile = profiles.get(match[1])
        return "@" + (profile.name if profile and profile.name else match[1])

    return _MENTION.sub(replace, text)


def message_text_parts(
    text: str, profiles: dict[str, SlackMetadata], own_user_id: str | None
) -> list[dict[str, str | bool | None]]:
    parts: list[dict[str, str | bool | None]] = []
    start = 0
    for match in _MENTION.finditer(text):
        if match.start() > start:
            parts.append({"text": text[start : match.start()]})
        profile = profiles.get(match[1])
        parts.append(
            {
                "text": "@" + (profile.name if profile and profile.name else match[1]),
                "user_id": match[1],
                "is_self": match[1] == own_user_id,
            }
        )
        start = match.end()
    if start < len(text):
        parts.append({"text": text[start:]})
    return parts


async def refresh_own_profile(
    db: AsyncSession, client: SlackClient, *, connection: SlackConnection
) -> SlackMetadata:
    return await lookup_metadata(
        db, client, connection=connection, kind="user", slack_id=connection.slack_user_id
    )


async def refresh_chat_metadata(
    db: AsyncSession,
    client: SlackClient,
    *,
    connection: SlackConnection,
    channel_id: str | None = None,
) -> None:
    """Фоновое обогащение существующих чатов: без сетевых вызовов при открытии UI."""
    query = sa.select(Chat).where(
        Chat.user_id == connection.user_id,
        Chat.slack_team_id == connection.team_id,
        Chat.slack_channel_id.is_not(None),
    )
    if channel_id is not None:
        query = query.where(Chat.slack_channel_id == channel_id)
    chats = list((await db.scalars(query)).all())
    await refresh_own_profile(db, client, connection=connection)
    if not chats:
        return
    chat_ids = [chat.id for chat in chats]
    authors = await db.scalars(
        sa.select(ChatMessage.author).where(ChatMessage.chat_id.in_(chat_ids)).distinct()
    )
    user_ids = {author for author in authors if _USER_ID.fullmatch(author)}
    user_ids.add(connection.slack_user_id)
    root_messages = await db.scalars(
        sa.select(ChatMessage)
        .join(Chat, Chat.id == ChatMessage.chat_id)
        .where(
            Chat.id.in_(chat_ids),
            ChatMessage.slack_ts == Chat.slack_thread_ts,
        )
    )
    roots = {message.chat_id: message for message in root_messages}
    contents = await db.scalars(
        sa.select(ChatMessage.content).where(
            ChatMessage.chat_id.in_(chat_ids), ChatMessage.content.contains("<@")
        )
    )
    for content in contents:
        user_ids.update(mentioned_user_ids(content))
    users: dict[str, SlackMetadata] = {}
    for user_id in sorted(user_ids):
        users[user_id] = await lookup_metadata(
            db, client, connection=connection, kind="user", slack_id=user_id
        )
    for chat in chats:
        assert chat.slack_channel_id is not None
        channel = await lookup_metadata(
            db, client, connection=connection, kind="conversation", slack_id=chat.slack_channel_id
        )
        if chat.slack_thread_ts:
            root = roots.get(chat.id)
            topic = "Обсуждение"
            if root and not root.deleted:
                text = _MENTION.sub(lambda match: users[match[1]].name or match[1], root.content)
                topic = " ".join(text.split()) or topic
            title = f"#{channel.name or chat.slack_channel_id}: {topic}"
        else:
            person = users.get(channel.peer_id or "")
            if channel.peer_id and person is None:
                person = await lookup_metadata(
                    db, client, connection=connection, kind="user", slack_id=channel.peer_id
                )
            direct_name = (person.name or channel.peer_id) if person else None
            title = direct_name or (
                "Личная переписка" if chat.slack_channel_type == "mpim" else chat.slack_channel_id
            )
        title = short_chat_title(title)
        if title != chat.title:
            # Получение имени не должно поднимать старый чат в списке активности.
            await db.execute(
                sa.update(Chat)
                .where(Chat.id == chat.id)
                .values(title=title, updated_at=Chat.updated_at)
            )

    await refresh_emoji_catalog(db, client, connection=connection)
