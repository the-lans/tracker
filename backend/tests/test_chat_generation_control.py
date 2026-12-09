"""
Остановка учитывает владельца, конкретный запуск и подтверждение Docker.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.users import User
from services import chat_generation
from services import chat_generation_control as control
from tasks import chat_generation as task_chat_generation
from tests.factories import make_user
from tests.test_plan_mode import _non_closing_session_factory


class TestChatGenerationControl:
    @pytest.mark.parametrize(
        "state,expected",
        [
            ("queued", "stopped"),
            ("awaiting_limit", "stopped"),
            ("running", "stopping"),
            ("stopping", "stopping"),
            ("idle", "idle"),
        ],
    )
    async def test_stop_api(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        state: str,
        expected: str,
    ) -> None:
        run_id = uuid.uuid4()
        chat = Chat(
            user_id=current_user.id,
            title="Чат",
            draft="Сохранённый черновик",
            reply_prompt="Новый промпт",
            generation_id=run_id,
            generation_status=state,
            generation_next_attempt_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        db_session.add(chat)
        await db_session.flush()
        db_session.add(
            ChatMessage(
                id=run_id,
                chat_id=chat.id,
                author="Я",
                content="",
                local_prompt="Запрос",
                local_status=state,
            )
        )
        await db_session.commit()
        for _ in range(2):
            response = await authed_client.post(
                f"/chats/{chat.id}/stop", json={"generation_id": str(run_id)}
            )
            assert response.status_code == 200
            assert response.json()["generation_status"] == expected
            assert response.json()["draft"] == "Сохранённый черновик"
            assert response.json()["reply_prompt"] == "Новый промпт"
        if state != "idle":
            await db_session.refresh(chat)
            assert chat.generation_next_attempt_at is None
            row = await db_session.get(ChatMessage, run_id, populate_existing=True)
            assert row is not None and row.local_status == expected and row.local_error is None
        stale = await authed_client.post(
            f"/chats/{chat.id}/stop", json={"generation_id": str(uuid.uuid4())}
        )
        assert stale.status_code == 409

    async def test_stop_foreign_chat(
        self, authed_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        owner = await make_user(db_session)
        run_id = uuid.uuid4()
        chat = Chat(
            user_id=owner.id, title="Чужой чат", generation_status="running", generation_id=run_id
        )
        db_session.add(chat)
        await db_session.commit()
        response = await authed_client.post(
            f"/chats/{chat.id}/stop", json={"generation_id": str(run_id)}
        )
        assert response.status_code == 404
        await db_session.refresh(chat)
        assert chat.generation_status == "running"

    @pytest.mark.parametrize("docker_failure", [False, True])
    async def test_finish_stop(
        self,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
        docker_failure: bool,
    ) -> None:
        run_id = uuid.uuid4()
        chat = Chat(
            user_id=current_user.id,
            title="Чат",
            draft="Старый ответ",
            generation_status="stopping",
            generation_id=run_id,
        )
        db_session.add(chat)
        await db_session.commit()
        docker = AsyncMock(
            side_effect=RuntimeError("Docker недоступен") if docker_failure else ["abc123", "", ""]
        )
        monkeypatch.setattr(control, "run_docker", docker)
        if docker_failure:
            with pytest.raises(RuntimeError):
                await control.finish_stop(db_session, chat_id=chat.id, generation_id=run_id)
        else:
            assert await control.finish_stop(db_session, chat_id=chat.id, generation_id=run_id)
            assert f"label=tracker.chat={chat.id}" in docker.await_args_list[0].args
            assert docker.await_args_list[1].args == ("rm", "--force", "abc123")
        await db_session.refresh(chat)
        assert chat.generation_status == ("stopping" if docker_failure else "stopped")
        assert chat.draft == "Старый ответ"
        if docker_failure:
            assert "Остановка ещё не подтверждена" in (chat.generation_error or "")
        docker.reset_mock()
        assert not await control.finish_stop(
            db_session, chat_id=chat.id, generation_id=uuid.uuid4()
        )
        docker.assert_not_awaited()

    async def test_stopping_blocks_next_run(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Чат",
            generation_status="stopping",
            generation_id=uuid.uuid4(),
        )
        db_session.add(chat)
        await db_session.commit()
        response = await authed_client.post(
            f"/chats/{chat.id}/generate", json={"prompt": "Новый запрос"}
        )
        assert response.status_code == 409
        assert (
            await db_session.scalar(sa.select(Chat.generation_status).where(Chat.id == chat.id))
            == "stopping"
        )

    async def test_real_stop_watcher(
        self,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Чат",
            generation_status="stopping",
            generation_id=uuid.uuid4(),
        )
        db_session.add(chat)
        await db_session.commit()
        monkeypatch.setattr(
            chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(chat_generation, "STOP_POLL_SECONDS", 0)
        assert chat.generation_id is not None
        with pytest.raises(control.ChatGenerationStopped):
            await chat_generation._watch_stop(chat.id, chat.generation_id)

    async def test_recovers_orphaned_stop(
        self,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Чат",
            generation_status="stopping",
            generation_id=uuid.uuid4(),
            generation_started_at=datetime.now(UTC) - timedelta(minutes=4),
        )
        db_session.add(chat)
        await db_session.commit()
        monkeypatch.setattr(
            task_chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(control, "run_docker", AsyncMock(return_value=""))
        await task_chat_generation.recover_chat_generations()
        await db_session.refresh(chat)
        assert chat.generation_status == "stopped"
