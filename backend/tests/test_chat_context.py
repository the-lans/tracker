"""Сброс сессии и граница контекста без удаления истории."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta, tzinfo

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.settings import DEFAULT_DAY_START_TIME
from db.models.users import User
from services import chats
from services.chats import context_messages_query
from services.system_settings import get_system_settings
from services.tracker_day import TRACKER_TIMEZONE


class TestContextReset:
    async def test_history_and_draft_survive(
        self, *, authed_client: AsyncClient, db_session: AsyncSession, current_user: User
    ) -> None:
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Личный диалог",
            slack_team_id="T1",
            slack_thread_ts="",
            session_id="old-session",
            draft="Черновик",
        )
        db_session.add(chat)
        await db_session.flush()
        old = ChatMessage(chat_id=chat.id, author="U1", content="Старый контекст")
        db_session.add(old)
        await db_session.commit()
        result = await authed_client.post(f"/chats/{chat.id}/reset-context")
        assert result.status_code == 200
        assert result.json()["context_started_at"] is not None
        await db_session.refresh(chat)
        assert chat.session_id is None
        assert chat.llm_account_id is None
        assert chat.draft == "Черновик"
        messages = await authed_client.get(f"/chats/{chat.id}/messages")
        assert [row["content"] for row in messages.json()] == ["Старый контекст"]
        assert list((await db_session.scalars(context_messages_query(chat))).all()) == [old]
        # Повторный импорт и правка старого сообщения не возвращают его в контекст.
        assert chat.context_started_at is not None
        assert chat.context_started_at.astimezone(TRACKER_TIMEZONE).time() == DEFAULT_DAY_START_TIME
        db_session.add_all(
            [
                ChatMessage(
                    chat_id=chat.id,
                    author="U1",
                    content="Поздний импорт",
                    slack_ts="1.000001",
                    created_at=datetime(2020, 1, 1, tzinfo=UTC),
                ),
                ChatMessage(
                    chat_id=chat.id,
                    author="U1",
                    content="Новое сообщение",
                    slack_ts="9999999999.000001",
                    created_at=chat.context_started_at + timedelta(seconds=1),
                ),
                ChatMessage(chat_id=chat.id, author="local", content="Новый локальный промпт"),
            ]
        )
        await db_session.commit()
        rows = list((await db_session.scalars(context_messages_query(chat))).all())
        assert [row.content for row in rows] == [
            "Старый контекст",
            "Новое сообщение",
            "Новый локальный промпт",
        ]
        assert (await authed_client.post(f"/chats/{chat.id}/reset-context")).status_code == 200
        await db_session.refresh(chat)
        assert chat.session_id is None

    @pytest.mark.parametrize("status", ["queued", "running", "awaiting_limit"])
    async def test_active_generation_is_protected(
        self,
        *,
        status: str,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Чат",
            session_id="keep",
            generation_status=status,
        )
        db_session.add(chat)
        await db_session.commit()
        assert (await authed_client.post(f"/chats/{chat.id}/reset-context")).status_code == 409
        await db_session.refresh(chat)
        assert chat.session_id == "keep"
        assert chat.context_started_at is None

    @pytest.mark.parametrize("status", ["sending", "unknown"])
    async def test_delivery_is_protected(
        self,
        *,
        status: str,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat = Chat(id=uuid.uuid4(), user_id=current_user.id, title="Чат", delivery_status=status)
        db_session.add(chat)
        await db_session.commit()
        assert (await authed_client.post(f"/chats/{chat.id}/reset-context")).status_code == 409

    async def test_channel_and_other_owner_are_protected(
        self,
        *,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        admin_user: User,
    ) -> None:
        channel = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Канал",
            slack_team_id="T1",
            slack_thread_ts="123.456",
        )
        other = Chat(id=uuid.uuid4(), user_id=admin_user.id, title="Чужой чат")
        db_session.add_all([channel, other])
        await db_session.commit()
        assert (await authed_client.post(f"/chats/{channel.id}/reset-context")).status_code == 409
        assert (await authed_client.post(f"/chats/{other.id}/reset-context")).status_code == 404
        assert (await authed_client.post(f"/chats/{uuid.uuid4()}/reset-context")).status_code == 404

    async def test_day_boundary_is_fixed_in_moscow_time(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="Диалог",
            context_started_at=datetime(2026, 12, 4, 5, tzinfo=UTC),
        )
        db_session.add(chat)
        await db_session.flush()
        for content, timestamp, slack in [
            ("До начала дня", datetime(2026, 12, 4, 4, 59, 59, tzinfo=UTC), True),
            ("Начало дня", datetime(2026, 12, 4, 5, tzinfo=UTC), True),
            ("Утро", datetime(2026, 12, 4, 6, tzinfo=UTC), True),
            ("Локальный промпт", datetime(2026, 12, 4, 7, tzinfo=UTC), False),
            ("Локальный вчера", datetime(2026, 12, 3, 20, tzinfo=UTC), False),
            ("Следующий день", datetime(2026, 12, 5, 6, tzinfo=UTC), True),
        ]:
            db_session.add(
                ChatMessage(
                    chat_id=chat.id,
                    author="U1",
                    content=content,
                    created_at=timestamp,
                    received_at=timestamp if not slack else datetime.now(UTC),
                    slack_ts=str(timestamp.timestamp()) if slack else None,
                )
            )
        await db_session.commit()
        rows = list((await db_session.scalars(context_messages_query(chat))).all())
        assert {row.content for row in rows} == {
            "Начало дня",
            "Утро",
            "Локальный промпт",
            "Следующий день",
        }

    @pytest.mark.parametrize(
        ("now", "start", "expected"),
        [
            (
                datetime(2026, 12, 4, 4, 59, tzinfo=UTC),
                time(8),
                datetime(2026, 12, 3, 5, tzinfo=UTC),
            ),
            (datetime(2026, 12, 4, 5, tzinfo=UTC), time(8), datetime(2026, 12, 4, 5, tzinfo=UTC)),
            (datetime(2026, 12, 4, 18, tzinfo=UTC), time(8), datetime(2026, 12, 4, 5, tzinfo=UTC)),
            (
                datetime(2026, 12, 4, 7, 29, tzinfo=UTC),
                time(10, 30),
                datetime(2026, 12, 3, 7, 30, tzinfo=UTC),
            ),
            (
                datetime(2026, 12, 4, 7, 30, tzinfo=UTC),
                time(10, 30),
                datetime(2026, 12, 4, 7, 30, tzinfo=UTC),
            ),
            (datetime(2026, 1, 1, 0, tzinfo=UTC), time(8), datetime(2025, 12, 31, 5, tzinfo=UTC)),
        ],
    )
    async def test_daily_setting_controls_reset_boundary(
        self,
        *,
        now: datetime,
        start: time,
        expected: datetime,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class Clock(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Clock:
                return cls.fromtimestamp(now.timestamp(), tz)

        monkeypatch.setattr(chats, "datetime", Clock)
        settings = await get_system_settings(db_session)
        settings.day_start_time = start
        chat = Chat(id=uuid.uuid4(), user_id=current_user.id, title="День Дейли")
        db_session.add(chat)
        await db_session.commit()
        result = await authed_client.post(f"/chats/{chat.id}/reset-context")
        assert result.status_code == 200
        await db_session.refresh(chat)
        assert chat.context_started_at == expected
        settings.day_start_time = time(23)
        db_session.add_all(
            [
                ChatMessage(
                    chat_id=chat.id,
                    author="U1",
                    content="До границы",
                    received_at=expected - timedelta(microseconds=1),
                ),
                ChatMessage(
                    chat_id=chat.id, author="U1", content="На границе", received_at=expected
                ),
            ]
        )
        await db_session.commit()
        rows = list((await db_session.scalars(context_messages_query(chat))).all())
        assert [row.content for row in rows] == ["На границе"]
