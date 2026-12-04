"""Кеш каталога emoji workspace: загружается один раз, изображения — по мере показа."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.slack import SlackClient, SlackError
from db.models.chats import SlackConnection, SlackMetadata
from services.slack_urls import slack_image_url

logger = get_logger("slack_emoji")

_NAME = re.compile(r"^[A-Za-z0-9_+\-]{1,128}$")
_CACHE_TTL = timedelta(days=1)
_RETRY_TTL = timedelta(minutes=5)


def resolve_custom_emoji(catalog: dict[str, Any], name: str) -> tuple[str | None, str | None]:
    seen: set[str] = set()
    current = name
    while current not in seen:
        seen.add(current)
        value = catalog.get(current)
        if isinstance(value, str) and value.startswith("alias:"):
            current = value[6:]
            if not _NAME.fullmatch(current):
                return None, None
            continue
        url = slack_image_url(value)
        if url:
            return url, None
        if current not in catalog and current != name:
            return None, current
        return None, None
    return None, None


async def refresh_emoji_catalog(
    db: AsyncSession, client: SlackClient, *, connection: SlackConnection, force: bool = False
) -> None:
    key = (connection.user_id, connection.team_id, "emoji_catalog", "workspace")
    now = datetime.now(UTC)
    marker = await db.get(SlackMetadata, key)
    if not force and marker and marker.expires_at > now:
        return
    owner = await db.scalar(
        sa.select(SlackConnection.user_id)
        .where(
            SlackConnection.user_id == connection.user_id,
            SlackConnection.team_id == connection.team_id,
        )
        .with_for_update()
    )
    if owner is None:
        return
    marker = await db.get(SlackMetadata, key, populate_existing=True)
    if not force and marker and marker.expires_at > now:
        return
    expires = now + _CACHE_TTL
    try:
        async with asyncio.timeout(5):
            response = await client.call("emoji.list", {})
        catalog = response.get("emoji")
        if not isinstance(catalog, dict):
            raise SlackError("некорректный каталог emoji")
    except (SlackError, TimeoutError) as exc:
        logger.warning(
            "slack_cache_refresh_failed",
            user_id=str(connection.user_id),
            error_type=type(exc).__name__,
            slack_code=exc.slack_code if isinstance(exc, SlackError) else None,
        )
        # Сбой чтения не удаляет последний рабочий каталог и не ломает сообщения.
        expires = now + _RETRY_TTL
    else:
        rows = []
        for name in catalog:
            if not isinstance(name, str) or not _NAME.fullmatch(name):
                continue
            url, alias = resolve_custom_emoji(catalog, name)
            rows.append(
                {
                    "user_id": connection.user_id,
                    "team_id": connection.team_id,
                    "kind": "emoji",
                    "slack_id": name,
                    "name": name,
                    "avatar_url": url,
                    "peer_id": alias,
                    "expires_at": expires,
                }
            )
        # Пакеты не превышают предел числа SQL-параметров драйвера.
        for offset in range(0, len(rows), 500):
            statement = insert(SlackMetadata).values(rows[offset : offset + 500])
            await db.execute(
                statement.on_conflict_do_update(
                    index_elements=[
                        SlackMetadata.user_id,
                        SlackMetadata.team_id,
                        SlackMetadata.kind,
                        SlackMetadata.slack_id,
                    ],
                    set_={
                        "avatar_url": statement.excluded.avatar_url,
                        "peer_id": statement.excluded.peer_id,
                        "expires_at": statement.excluded.expires_at,
                    },
                )
            )
        await db.execute(
            sa.delete(SlackMetadata).where(
                SlackMetadata.user_id == connection.user_id,
                SlackMetadata.team_id == connection.team_id,
                SlackMetadata.kind == "emoji",
                SlackMetadata.expires_at != expires,
            )
        )
    statement = insert(SlackMetadata).values(
        user_id=connection.user_id,
        team_id=connection.team_id,
        kind="emoji_catalog",
        slack_id="workspace",
        expires_at=expires,
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[
                SlackMetadata.user_id,
                SlackMetadata.team_id,
                SlackMetadata.kind,
                SlackMetadata.slack_id,
            ],
            set_={"expires_at": expires},
        )
    )
