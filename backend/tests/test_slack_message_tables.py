"""Полный снимок таблицы переживает поиск, повторы и редактирование."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services.slack_events import _save_message
from tests.test_slack_events import FakeSlack


class TestSlackMessageTables:
    async def test_partial_snapshot(self, db_session: AsyncSession, current_user: User) -> None:
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Таблица",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add_all(
            [chat, SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")]
        )
        await db_session.commit()
        stamp = f"{(datetime.now(UTC) - timedelta(minutes=1)).timestamp():.6f}"
        table = {
            "type": "table",
            "rows": [
                [{"type": "raw_text", "text": "Колонка"}],
                [{"type": "raw_text", "text": "Значение"}],
            ],
        }
        item = {"ts": stamp, "user": "U2", "text": "Итоги", "blocks": [table]}
        client = cast(SlackClient, FakeSlack())
        assert await _save_message(db=db_session, client=client, chat=chat, item=item)
        await db_session.commit()

        saved = (
            await db_session.scalars(select(ChatMessage).where(ChatMessage.chat_id == chat.id))
        ).one()
        assert "Значение" in saved.content
        assert saved.slack_blocks == [table]
        partial = {"ts": stamp, "user": "U2", "text": "Итоги"}
        assert not await _save_message(db=db_session, client=client, chat=chat, item=partial)
        await db_session.refresh(saved)
        assert "Значение" in saved.content
        changed = {**partial, "edited": {"ts": str(float(stamp) + 1)}, "blocks": []}
        assert await _save_message(db=db_session, client=client, chat=chat, item=changed)
        await db_session.refresh(saved)
        assert saved.content == "Итоги" and saved.slack_blocks == []
