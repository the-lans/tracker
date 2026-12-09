"""Личные сроки автоскрытия, защита работающих чатов и API профиля."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.chat_auto_hide import hide_inactive_chats
from tests.factories import make_user

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


class TestChatAutoHide:
    async def test_profile_setting(self, authed_client: AsyncClient) -> None:
        assert (await authed_client.get("/profile")).json()["chat_auto_hide_days"] == 14
        for days in (30, 0, 14):
            response = await authed_client.put("/profile/chat-auto-hide", json={"days": days})
            assert response.status_code == 200
            assert response.json()["chat_auto_hide_days"] == days
            assert (await authed_client.get("/profile")).json()["chat_auto_hide_days"] == days

    @pytest.mark.parametrize("days", [-1, 3651, 1.5, True, "14", None])
    async def test_invalid_setting(self, authed_client: AsyncClient, days: object) -> None:
        response = await authed_client.put("/profile/chat-auto-hide", json={"days": days})
        assert response.status_code == 422

    @pytest.mark.parametrize(
        "days,age,expected",
        [(14, 15, True), (14, 14, True), (14, 13, False), (0, 30, False), (30, 15, False)],
    )
    async def test_personal_deadline(
        self,
        db_session: AsyncSession,
        current_user: User,
        days: int,
        age: int,
        expected: bool,
    ) -> None:
        current_user.chat_auto_hide_days = days
        other = await make_user(db_session)
        other.chat_auto_hide_days = 0
        old = NOW - timedelta(days=age)
        chat = Chat(
            user_id=current_user.id, title="Старая переписка", created_at=old, updated_at=NOW
        )
        other_chat = Chat(user_id=other.id, title="Другой пользователь", created_at=old)
        db_session.add_all([chat, other_chat])
        await db_session.flush()
        db_session.add_all(
            [
                ChatMessage(chat_id=chat.id, author="A", content="Последнее", created_at=old),
                ChatMessage(
                    chat_id=chat.id,
                    author="A",
                    content="Поздний импорт",
                    created_at=old - timedelta(days=5),
                ),
                ChatMessage(
                    chat_id=chat.id, author="A", content="Удалено", deleted=True, created_at=NOW
                ),
            ]
        )
        await db_session.commit()
        assert await hide_inactive_chats(db_session, now=NOW) == int(expected)
        await db_session.refresh(chat)
        await db_session.refresh(other_chat)
        assert chat.hidden is expected
        assert chat.hidden_at == (NOW if expected else None)
        assert chat.updated_at == NOW
        assert not other_chat.hidden
        assert await hide_inactive_chats(db_session, now=NOW) == 0

    @pytest.mark.parametrize(
        "state",
        [
            "empty",
            "fresh_message",
            "draft",
            "prompt",
            "queued",
            "running",
            "stopping",
            "awaiting_limit",
            "sending",
            "unknown",
            "hidden",
        ],
    )
    async def test_preserves_active_chats(
        self,
        db_session: AsyncSession,
        current_user: User,
        state: str,
    ) -> None:
        chat = Chat(user_id=current_user.id, title=state, created_at=NOW - timedelta(days=30))
        if state == "draft":
            chat.draft = "Неотправленный ответ"
        elif state == "prompt":
            chat.reply_prompt = "Неотправленный промпт"
        elif state in ("queued", "running", "awaiting_limit", "stopping"):
            chat.generation_status = state
        elif state in ("sending", "unknown"):
            chat.delivery_status = state
        elif state == "hidden":
            chat.hidden = True
            chat.hidden_at = NOW - timedelta(days=3)
        db_session.add(chat)
        await db_session.flush()
        if state == "fresh_message":
            db_session.add(
                ChatMessage(chat_id=chat.id, author="A", content="Свежий ответ", created_at=NOW)
            )
        await db_session.commit()
        assert await hide_inactive_chats(db_session, now=NOW) == int(state == "empty")
        await db_session.refresh(chat)
        assert chat.hidden is (state in ("empty", "hidden"))
        if state == "hidden":
            assert chat.hidden_at == NOW - timedelta(days=3)
