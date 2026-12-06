"""Чтение конкретного снимка не скрывает сообщения, пришедшие позже."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.chat_read_state import mark_read, mark_unread
from services.chats import create_chat


class TestChatReadState:
    async def test_monotonic_read_boundary(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        chat = await create_chat(db_session, user=current_user, title="Переписка")
        first = datetime.now(UTC)
        second = first + timedelta(seconds=1)
        await mark_unread(db_session, chat, first)
        await mark_unread(db_session, chat, second)
        await mark_read(db_session, chat, first)
        await db_session.refresh(chat)
        assert chat.read_at == first and chat.unread_at == second
        await mark_read(db_session, chat, second + timedelta(days=1))
        await mark_read(db_session, chat, first)
        await db_session.refresh(chat)
        assert chat.read_at == second

    async def test_api_ownership_and_timezone(
        self,
        db_session: AsyncSession,
        current_user: User,
        admin_user: User,
        authed_client: AsyncClient,
    ) -> None:
        own = await create_chat(db_session, user=current_user, title="Моя")
        other = await create_chat(db_session, user=admin_user, title="Чужая")
        at = datetime.now(UTC)
        await mark_unread(db_session, own, at)
        await db_session.commit()
        response = await authed_client.get("/chats")
        assert next(item for item in response.json() if item["id"] == str(own.id))["unread"]
        assert (
            await authed_client.post(f"/chats/{other.id}/read", json={"at": at.isoformat()})
        ).status_code == 404
        assert (
            await authed_client.post(f"/chats/{own.id}/read", json={"at": "2026-12-06T10:00:00"})
        ).status_code == 422
        assert (
            await authed_client.post(f"/chats/{own.id}/read", json={"at": at.isoformat()})
        ).status_code == 204
        assert not (await authed_client.get(f"/chats/{own.id}")).json()["unread"]

    async def test_empty_chat(self, db_session: AsyncSession, current_user: User) -> None:
        chat = await create_chat(db_session, user=current_user, title="Пустая")
        await mark_read(db_session, chat, datetime.now(UTC) + timedelta(days=1))
        await db_session.refresh(chat)
        assert chat.read_at is None

    async def test_expired_snapshot(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        old = datetime.now(UTC) - timedelta(days=16)
        chat = Chat(
            user_id=current_user.id,
            title="Старая переписка",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
            unread_at=old,
        )
        db_session.add(chat)
        await db_session.flush()
        db_session.add(
            ChatMessage(
                chat_id=chat.id, author="U2", content="Старое", created_at=old, received_at=old
            )
        )
        await db_session.commit()
        page = (await authed_client.get(f"/chats/{chat.id}/messages/page")).json()
        assert page["items"] == []
        assert datetime.fromisoformat(page["expired_unread_at"]) == old
        later = datetime.now(UTC)
        await mark_unread(db_session, chat, later)
        await db_session.commit()
        assert (
            await authed_client.post(
                f"/chats/{chat.id}/read", json={"at": page["expired_unread_at"]}
            )
        ).status_code == 204
        await db_session.refresh(chat)
        assert chat.read_at == old and chat.unread_at == later

    async def test_reply_marker(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        at = datetime.now(UTC)
        chat = Chat(
            user_id=current_user.id,
            title="Ответ",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
            unread_at=at,
            response_completed_at=at,
        )
        db_session.add(chat)
        await db_session.commit()
        page = (await authed_client.get(f"/chats/{chat.id}/messages/page")).json()
        assert page["expired_unread_at"] is None
