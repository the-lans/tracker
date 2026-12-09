"""Долговечные дополнительные промпты и границы текущего запуска."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services.chat_followups import ChatFollowups, followup_query, queue_followup
from services.chat_generation_control import request_stop
from services.crypto import decrypt
from services.errors import ConflictError, NotFoundError, ValidationError
from tests.test_plan_mode import _non_closing_session_factory


class TestChatFollowups:
    @pytest.mark.parametrize("status", ["queued", "running", "awaiting_limit"])
    async def test_queue_preserves_generation(
        self, db_session: AsyncSession, current_user: User, status: str
    ) -> None:
        generation_id = uuid.uuid4()
        chat = Chat(
            user_id=current_user.id,
            title="Поток",
            draft="Мой черновик",
            generation_id=generation_id,
            generation_status=status,
        )
        db_session.add(chat)
        await db_session.commit()
        await queue_followup(
            db_session,
            user=current_user,
            chat_id=chat.id,
            generation_id=generation_id,
            prompt="Дополнение {{chat.title}}",
        )
        messages = await db_session.get(Chat, chat.id)
        assert messages is not None and messages.generation_id == generation_id
        assert messages.draft == "Мой черновик" and messages.generation_status == status
        row = await db_session.scalar(followup_query(chat.id, generation_id))
        assert row is not None and row.local_status == "queued"
        assert row.rendered_prompt == "Дополнение Поток"
        assert decrypt(row.local_input_encrypted or "") == "Дополнение Поток"
        assert "Дополнение" not in (row.local_input_encrypted or "")
        await request_stop(
            db_session, user=current_user, chat_id=chat.id, generation_id=generation_id
        )
        await db_session.refresh(row)
        assert row.local_status == "stopped" and row.local_input_encrypted is None

    @pytest.mark.parametrize("status", ["idle", "failed", "stopping", "stopped"])
    async def test_finished_flow_rejects_followup(
        self, db_session: AsyncSession, current_user: User, status: str
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Поток",
            generation_id=uuid.uuid4(),
            generation_status=status,
        )
        db_session.add(chat)
        await db_session.commit()
        assert chat.generation_id is not None
        with pytest.raises(ConflictError):
            await queue_followup(
                db_session,
                user=current_user,
                chat_id=chat.id,
                generation_id=chat.generation_id,
                prompt="Ещё",
            )

    async def test_api_access_and_payload(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        admin_user: User,
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Поток",
            generation_id=uuid.uuid4(),
            generation_status="running",
        )
        other = Chat(
            user_id=admin_user.id,
            title="Чужой",
            generation_id=uuid.uuid4(),
            generation_status="running",
        )
        db_session.add_all([chat, other])
        await db_session.commit()
        endpoint = f"/chats/{chat.id}/followups"
        assert (
            await authed_client.post(
                endpoint, json={"generation_id": str(uuid.uuid4()), "prompt": "Ещё"}
            )
        ).status_code == 409
        assert (
            await authed_client.post(
                f"/chats/{other.id}/followups",
                json={"generation_id": str(other.generation_id), "prompt": "Ещё"},
            )
        ).status_code == 404
        assert (
            await authed_client.post(
                endpoint, json={"generation_id": str(chat.generation_id), "prompt": "  "}
            )
        ).status_code == 422
        result = await authed_client.post(
            endpoint, json={"generation_id": str(chat.generation_id), "prompt": "Ещё"}
        )
        assert result.status_code == 202
        rows = (await authed_client.get(f"/chats/{chat.id}/messages")).json()
        assert len(rows) == 1 and rows[0]["parent_generation_id"] == str(chat.generation_id)
        assert "local_input_encrypted" not in rows[0]
        assert chat.generation_id is not None
        with pytest.raises(NotFoundError):
            await queue_followup(
                db_session,
                user=admin_user,
                chat_id=chat.id,
                generation_id=chat.generation_id,
                prompt="Ещё",
            )
        with pytest.raises(ValidationError):
            await queue_followup(
                db_session,
                user=current_user,
                chat_id=chat.id,
                generation_id=chat.generation_id,
                prompt=" ",
            )

    async def test_ack_scope(self, db_session: AsyncSession, current_user: User) -> None:
        chat = Chat(user_id=current_user.id, title="Поток")
        db_session.add(chat)
        await db_session.flush()
        generation_id = uuid.uuid4()
        row = ChatMessage(
            chat_id=chat.id,
            author="Я",
            content="",
            local_prompt="Ещё",
            parent_generation_id=generation_id,
            local_status="injecting",
        )
        db_session.add(row)
        await db_session.commit()
        factory = _non_closing_session_factory(db_session)
        wrong = ChatFollowups(chat.id, uuid.uuid4(), factory)
        await wrong.taken(str(row.id))
        await db_session.refresh(row)
        assert row.local_status == "injecting"
        observer = ChatFollowups(chat.id, generation_id, factory)
        await observer.taken(str(row.id))
        await db_session.refresh(row)
        assert row.local_status == "injected"
        await observer.returned(str(row.id))
        await db_session.refresh(row)
        assert row.local_status == "injected"
        row.local_status = "stopped"
        await db_session.commit()
        await observer.taken(str(row.id))
        await db_session.refresh(row)
        assert row.local_status == "stopped"

    async def test_result_access(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        admin_user: User,
    ) -> None:
        generation_id = uuid.uuid4()
        chat = Chat(user_id=current_user.id, title="Поток", draft="Моя правка")
        other = Chat(user_id=admin_user.id, title="Чужой")
        db_session.add_all([chat, other])
        await db_session.flush()
        db_session.add(
            ChatMessage(
                id=generation_id,
                chat_id=chat.id,
                author="Я",
                content="Исходный ответ",
                local_prompt="Вопрос",
                local_status="idle",
            )
        )
        await db_session.commit()
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                parent_generation_id=generation_id,
                author="Я",
                content="Ответ на уточнение",
                local_prompt="Ещё",
                local_status="idle",
            )
        )
        await db_session.commit()
        path = f"/chats/{chat.id}/generations/{generation_id}/result"
        result = await authed_client.get(path)
        assert result.status_code == 200 and result.json() == {
            "content": "Ответ на уточнение",
            "draft": "Моя правка",
        }
        assert (
            await authed_client.get(f"/chats/{other.id}/generations/{generation_id}/result")
        ).status_code == 404
        assert (
            await authed_client.get(f"/chats/{chat.id}/generations/{uuid.uuid4()}/result")
        ).status_code == 404
