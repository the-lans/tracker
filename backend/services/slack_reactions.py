"""Только чтение реакций Slack: полные снимки вместо счётчиков по событиям."""

from __future__ import annotations

import re
import uuid
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError
from db.models.chats import Chat, ChatMessage, SlackConnection
from services.slack_emoji import refresh_emoji_catalog

_REACTION_NAME = re.compile(r"^[A-Za-z0-9_+\-]+(?:::skin-tone-[2-6]){0,2}$")


def normalize_reactions(value: Any) -> list[dict[str, str | int]]:
    if not isinstance(value, list):
        return []
    counts: dict[str, int] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        name, count = item.get("name"), item.get("count")
        if (
            isinstance(name, str)
            and len(name) <= 128
            and _REACTION_NAME.fullmatch(name)
            and isinstance(count, int)
            and not isinstance(count, bool)
            and count > 0
        ):
            counts[name] = count
    return [{"name": name, "count": counts[name]} for name in sorted(counts)]


async def save_reactions(
    db: AsyncSession, *, chat_id: uuid.UUID, timestamp: str, reactions: Any
) -> bool:
    normalized = normalize_reactions(reactions)
    changed = await db.scalar(
        sa.update(ChatMessage)
        .where(
            ChatMessage.chat_id == chat_id,
            ChatMessage.slack_ts == timestamp,
            ChatMessage.deleted.is_(False),
            ChatMessage.reactions.is_distinct_from(normalized),
        )
        .values(reactions=normalized)
        .returning(ChatMessage.id)
    )
    return changed is not None


async def message_snapshot(client: SlackClient, *, channel: str, timestamp: str) -> dict[str, Any]:
    """Адресный снимок одинаково работает для корня и ответа внутри треда."""
    snapshot = await client.call(
        "reactions.get", {"channel": channel, "timestamp": timestamp, "full": True}
    )
    message = snapshot.get("message")
    if (
        snapshot.get("type") != "message"
        or snapshot.get("channel") != channel
        or not isinstance(message, dict)
        or message.get("ts") != timestamp
    ):
        raise SlackError("некорректный снимок сообщения", transient=True)
    return message


async def process_reaction_event(
    db: AsyncSession, client: SlackClient, *, connection: SlackConnection, event: dict[str, Any]
) -> None:
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "message":
        return
    channel, timestamp = item.get("channel"), item.get("ts")
    if not isinstance(channel, str) or not isinstance(timestamp, str):
        return
    # Один порядок блокировок для событий и фонового чтения истории.
    chats = list(
        (
            await db.scalars(
                sa.select(Chat)
                .join(ChatMessage, ChatMessage.chat_id == Chat.id)
                .where(
                    Chat.user_id == connection.user_id,
                    Chat.slack_team_id == connection.team_id,
                    Chat.slack_channel_id == channel,
                    ChatMessage.slack_ts == timestamp,
                    ChatMessage.deleted.is_(False),
                )
                .order_by(Chat.id)
                .with_for_update(of=Chat)
            )
        ).all()
    )
    if not chats:
        return
    try:
        message = await message_snapshot(client, channel=channel, timestamp=timestamp)
    except SlackError as exc:
        if exc.slack_code in {
            "message_not_found",
            "channel_not_found",
            "not_in_channel",
            "no_permission",
        }:
            return
        raise
    await refresh_emoji_catalog(db, client, connection=connection)
    for chat in chats:
        await save_reactions(
            db, chat_id=chat.id, timestamp=timestamp, reactions=message.get("reactions")
        )
