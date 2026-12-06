"""Каталог личных исключений Slack с общим кешем читаемых имён."""

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient
from db.models.chats import SlackConnection
from services.slack_metadata import lookup_metadata


async def conversation_choices(
    db: AsyncSession, client: SlackClient, *, connection: SlackConnection
) -> list[dict[str, str]]:
    channels = await client.conversations(types="public_channel,private_channel,im,mpim")
    choices: dict[str, str] = {}
    for item in channels:
        channel_id = item.get("id")
        if not isinstance(channel_id, str):
            continue
        name = item.get("name")
        peer = item.get("user")
        if isinstance(name, str) and name:
            label = "#" + name
        elif isinstance(peer, str):
            profile = await lookup_metadata(
                db, client, connection=connection, kind="user", slack_id=peer
            )
            label = profile.name or peer
        else:
            label = channel_id
        choices[channel_id] = label
    for channel in connection.excluded_channel_ids or []:
        choices.setdefault(channel, channel)
    return [
        {"id": key, "name": name} for key, name in sorted(choices.items(), key=lambda item: item[1])
    ]


async def update_exclusions(
    db: AsyncSession, *, connection: SlackConnection, channel_ids: list[str]
) -> None:
    """Вызывается под блокировкой подключения; повторное включение требует backfill."""
    selected = set(channel_ids)
    restored = set(connection.excluded_channel_ids or []) - selected
    pending = dict(connection.channel_backfill or {})
    pending.update({channel: uuid.uuid4().hex for channel in restored})
    connection.channel_backfill = {
        channel: token for channel, token in pending.items() if channel not in selected
    }
    connection.excluded_channel_ids = sorted(selected)
    connection.unavailable_reads = {
        key: entry
        for key, entry in (connection.unavailable_reads or {}).items()
        if entry["channel_id"] not in selected
    }
    await db.commit()


async def complete_backfill(
    db: AsyncSession, *, connection: SlackConnection, channel: str, token: str
) -> None:
    # Удаляем только исполненный запрос, сохраняя новые запросы параллельной правки.
    await db.execute(
        sa.update(SlackConnection)
        .where(
            SlackConnection.user_id == connection.user_id,
            SlackConnection.team_id == connection.team_id,
            SlackConnection.channel_backfill[channel].astext == token,
        )
        .values(channel_backfill=SlackConnection.channel_backfill.op("-")(channel))
        .execution_options(synchronize_session=False)
    )
    await db.refresh(connection, ["channel_backfill"])
