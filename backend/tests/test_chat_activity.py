"""Изоляция, дедупликация и общий бюджет журналов активности чатов."""

import asyncio
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chat_activity import ChatActivityJournal
from db.models.chats import Chat
from db.models.enums import EnvVariableScope
from db.models.env_vars import EnvVariable
from db.models.users import User
from services import activity_stream, agent_activity, chat_activity
from services.chat_activity import append_chat_activity, read_chat_activity
from services.chats import create_chat
from services.crypto import encrypt
from tests.test_plan_mode import _non_closing_session_factory


async def running_chat(db: AsyncSession, user: User) -> Chat:
    chat = await create_chat(db, user=user, title="Активность")
    chat.generation_id = uuid.uuid4()
    chat.generation_status = "running"
    await db.commit()
    return chat


def event(number: int) -> dict[str, Any]:
    return {
        "kind": "tool_start",
        "event_id": str(number),
        "summary": "Read",
        "details": "Чтение файла",
    }


class TestChatActivity:
    async def test_deduplication_and_isolation(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        chat = await running_chat(db_session, current_user)
        generation_id = chat.generation_id
        assert generation_id is not None
        for _ in range(2):
            await append_chat_activity(
                db_session, chat_id=chat.id, generation_id=generation_id, event=event(1)
            )
        page = await read_chat_activity(db_session, chat=chat, generation_id=generation_id, after=0)
        assert len(page["events"]) == 1 and page["last_sequence"] == 1
        chat.generation_id = uuid.uuid4()
        await db_session.commit()
        await append_chat_activity(
            db_session, chat_id=chat.id, generation_id=generation_id, event=event(2)
        )
        assert (
            await read_chat_activity(db_session, chat=chat, generation_id=generation_id, after=1)
        )["events"] == []

    async def test_cleanup_budget(
        self, db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        finished = await running_chat(db_session, current_user)
        active = await running_chat(db_session, current_user)
        for chat in [finished, active]:
            assert chat.generation_id is not None
            await append_chat_activity(
                db_session, chat_id=chat.id, generation_id=chat.generation_id, event=event(1)
            )
        finished.generation_status = "idle"
        await db_session.commit()

        async def budget(db: AsyncSession) -> int:
            return 1

        monkeypatch.setattr(agent_activity, "budget_bytes", budget)
        assert await agent_activity.cleanup_activity(db_session) == 1
        assert finished.generation_id is not None and active.generation_id is not None
        first = await db_session.get(ChatActivityJournal, finished.generation_id)
        second = await db_session.get(ChatActivityJournal, active.generation_id)
        assert first and first.deleted and first.payload_bytes == 0
        assert second and not second.deleted and second.payload_bytes > 0

    async def test_api_access(
        self,
        db_session: AsyncSession,
        current_user: User,
        admin_user: User,
        authed_client: AsyncClient,
    ) -> None:
        own = await running_chat(db_session, current_user)
        other = await running_chat(db_session, admin_user)
        assert other.generation_id is not None
        await append_chat_activity(
            db_session, chat_id=other.id, generation_id=other.generation_id, event=event(1)
        )
        assert (
            await authed_client.get(f"/chats/{other.id}/activity/{other.generation_id}")
        ).status_code == 404
        response = await authed_client.get(f"/chats/{own.id}/activity/{other.generation_id}")
        assert response.status_code == 200 and response.json()["events"] == []

    async def test_publisher_secrets(
        self,
        db_session: AsyncSession,
        current_user: User,
        redis_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        db_session.add(
            EnvVariable(
                key="CHAT_TEST_SECRET",
                value_encrypted=encrypt("private-test-value"),
                is_secret=True,
                scope=EnvVariableScope.GLOBAL,
            )
        )
        chat = await running_chat(db_session, current_user)
        generation_id = chat.generation_id
        assert generation_id is not None
        monkeypatch.setattr(
            chat_activity, "async_session_factory", _non_closing_session_factory(db_session)
        )
        publisher = chat_activity.ChatActivityPublisher(
            redis_client, chat_id=chat.id, generation_id=generation_id
        )
        assert publisher.context.task_id is None
        await publisher(
            {
                "kind": "tool_start",
                "event_id": "secret-read",
                "summary": "Read",
                "details": {"file_path": "access_task.txt"},
            }
        )
        await publisher(
            {
                "kind": "text",
                "event_id": "text",
                "summary": "Ответ private-test-value",
                "details": "private-test-value",
            }
        )
        await publisher.drain()
        page = await read_chat_activity(db_session, chat=chat, generation_id=generation_id, after=0)
        assert len(page["events"]) == 2
        assert "private-test-value" not in str(page["events"])
        assert "access_task.txt" in page["events"][0]["details"]

    async def test_drain_timeout(
        self,
        db_session: AsyncSession,
        current_user: User,
        redis_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        chat = await running_chat(db_session, current_user)
        assert chat.generation_id is not None
        original_append = chat_activity.append_chat_activity

        async def delayed_append(db: AsyncSession, **kwargs: Any) -> None:
            await original_append(db, **kwargs)
            await asyncio.sleep(0.5)

        monkeypatch.setattr(
            chat_activity, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(chat_activity, "append_chat_activity", delayed_append)
        monkeypatch.setattr(activity_stream, "DRAIN_TIMEOUT_SECONDS", 0.15)
        publisher = chat_activity.ChatActivityPublisher(
            redis_client, chat_id=chat.id, generation_id=chat.generation_id
        )
        for number in range(3):
            await publisher(event(number))
        await publisher.drain()
        page = await read_chat_activity(
            db_session, chat=chat, generation_id=chat.generation_id, after=0
        )
        assert len(page["events"]) == 1 and page["truncated"]

    async def test_duplicate_callbacks(self, db_session: AsyncSession, current_user: User) -> None:
        chat = await running_chat(db_session, current_user)
        assert chat.generation_id is not None
        for _ in range(2):
            await append_chat_activity(
                db_session, chat_id=chat.id, generation_id=chat.generation_id, event=event(1)
            )
        await chat_activity.finish_chat_activity(
            db_session,
            chat_id=chat.id,
            generation_id=chat.generation_id,
            expected=2,
            incomplete=False,
        )
        page = await read_chat_activity(
            db_session, chat=chat, generation_id=chat.generation_id, after=0
        )
        assert len(page["events"]) == 1 and not page["truncated"]
