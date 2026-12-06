"""Отметка списка относится к сообщению, а не к изменению чата."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services import chats


class TestLastMessage:
    async def test_latest_visible_message(
        self, authed_client: AsyncClient, db_session: AsyncSession, current_user: User
    ) -> None:
        now = datetime.now(UTC)
        local = Chat(user_id=current_user.id, title="Локальный", draft="Черновик")
        direct = Chat(
            user_id=current_user.id,
            title="Личный",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
            draft="",
        )
        empty = Chat(user_id=current_user.id, title="Пустой", draft="")
        db_session.add_all([local, direct, empty])
        await db_session.flush()
        latest = now - timedelta(hours=2)
        db_session.add_all(
            [
                ChatMessage(chat_id=local.id, author="A", content="Последнее", created_at=latest),
                ChatMessage(
                    chat_id=local.id,
                    author="A",
                    content="Поздно загруженное старое",
                    created_at=now - timedelta(days=2),
                ),
                ChatMessage(
                    chat_id=local.id, author="A", content="Удалено", deleted=True, created_at=now
                ),
                ChatMessage(
                    chat_id=direct.id,
                    author="A",
                    content="За пределами окна",
                    created_at=now - timedelta(days=30),
                ),
            ]
        )
        await db_session.commit()
        response = await authed_client.get("/chats")
        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()}
        assert datetime.fromisoformat(rows[str(local.id)]["last_message_at"]) == latest
        assert rows[str(empty.id)]["last_message_at"] is None
        assert rows[str(direct.id)]["last_message_at"] is None
        local.draft = "Новый черновик"
        await db_session.commit()
        rows = {row["id"]: row for row in (await authed_client.get("/chats")).json()}
        assert datetime.fromisoformat(rows[str(local.id)]["last_message_at"]) == latest

    async def test_chat_deleted_between_reads(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        removed = Chat(user_id=current_user.id, title="Удаляемый", draft="")
        empty = Chat(user_id=current_user.id, title="Без сообщений", draft="")
        db_session.add_all([removed, empty])
        await db_session.commit()
        original = chats.last_message_times

        async def delete_before_timestamps(
            db: AsyncSession, items: list[Chat]
        ) -> dict[uuid.UUID, datetime | None]:
            assert {chat.id for chat in items} == {removed.id, empty.id}
            # Воспроизводим порядок двух SELECT и конкурентного удаления уборщиком.
            await db.execute(sa.delete(Chat).where(Chat.id == removed.id))
            return await original(db, items)

        monkeypatch.setattr(chats, "last_message_times", delete_before_timestamps)
        response = await authed_client.get("/chats")
        assert response.status_code == 200
        rows = response.json()
        assert [row["id"] for row in rows] == [str(empty.id)]
        assert rows[0]["last_message_at"] is None
