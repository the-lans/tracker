"""Отметка списка относится к сообщению, а не к изменению чата."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User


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
