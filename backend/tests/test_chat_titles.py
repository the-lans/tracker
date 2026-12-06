"""Названия чатов ограничены 162 символами и дополнительным троеточием."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.chat_prompts import chat_context
from services.chat_titles import short_chat_title


class TestShortTitle:
    @pytest.mark.parametrize("size", [0, 159, 161, 162, 163, 200, 1000])
    def test_limit(self, size: int) -> None:
        text = "я" * size
        shortened = short_chat_title(text)
        assert len(shortened) <= 165
        assert shortened == (text if size <= 162 else "я" * 162 + "...")
        assert short_chat_title(shortened) == shortened

    def test_unicode(self) -> None:
        text = "🙂" * 163
        assert short_chat_title(text) == "🙂" * 162 + "..."

    def test_prompt_title(self) -> None:
        chat = Chat(id=uuid.uuid4(), user_id=uuid.uuid4(), title="я" * 200, draft="")
        assert chat_context(chat)["chat.title"] == "я" * 162 + "..."
        assert chat.title == "я" * 200


class TestTitleApi:
    @pytest.mark.parametrize("size", [162, 163, 200])
    async def test_create(
        self, size: int, authed_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        response = await authed_client.post("/chats", json={"title": "я" * size})
        assert response.status_code == 201
        data = response.json()
        expected = "я" * size if size == 162 else "я" * 162 + "..."
        assert data["title"] == expected
        chat = await db_session.get(Chat, uuid.UUID(data["id"]))
        assert chat is not None and chat.title == expected

    async def test_existing_title_and_message(
        self, authed_client: AsyncClient, db_session: AsyncSession, current_user: User
    ) -> None:
        original = "Старая тема " + "я" * 188
        assert len(original) == 200
        chat = Chat(user_id=current_user.id, title=original, draft="")
        db_session.add(chat)
        await db_session.flush()
        content = "Полный текст сообщения " * 100
        db_session.add(ChatMessage(chat_id=chat.id, author="Собеседник", content=content))
        await db_session.commit()
        expected = original[:162] + "..."
        detail = (await authed_client.get(f"/chats/{chat.id}")).json()
        listing = (await authed_client.get("/chats")).json()
        assert detail["title"] == expected
        assert next(row for row in listing if row["id"] == str(chat.id))["title"] == expected
        preview = await authed_client.post(
            f"/chats/{chat.id}/prompt/preview", json={"text": "{{chat.title}}"}
        )
        assert preview.status_code == 200 and preview.json()["rendered_text"] == expected
        messages = (await authed_client.get(f"/chats/{chat.id}/messages")).json()
        assert messages[0]["content"] == content
        await db_session.refresh(chat)
        assert chat.title == original
