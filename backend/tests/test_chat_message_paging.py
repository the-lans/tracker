"""Порционная история: устойчивый курсор, ограничения доступа и окно личных чатов."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services.chats import message_cursor
from services.system_settings import get_system_settings


class TestMessagePaging:
    async def test_history_and_updates(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        chat = Chat(user_id=current_user.id, title="Длинный чат")
        db_session.add(chat)
        await db_session.flush()
        at = datetime.now(UTC)
        # Одинаковое время проверяет второй компонент курсора.
        rows = [
            ChatMessage(
                id=uuid.UUID(int=i + 1),
                chat_id=chat.id,
                author="U2",
                content=str(i),
                received_at=at,
                created_at=at,
            )
            for i in range(125)
        ]
        db_session.add_all(rows)
        await db_session.commit()
        url = f"/chats/{chat.id}/messages/page"
        page = (await authed_client.get(url)).json()
        assert len(page["items"]) == 50 and page["has_more"]
        assert [x["content"] for x in page["items"]] == [str(i) for i in range(75, 125)]
        ids = [x["id"] for x in page["items"]]
        # Между страницами добавилось новое сообщение, а опорное удалилось.
        added = ChatMessage(
            chat_id=chat.id, author="U2", content="Новое", received_at=at + timedelta(seconds=1)
        )
        db_session.add(added)
        await db_session.delete(rows[75])
        await db_session.commit()
        second = (await authed_client.get(url, params={"before": page["older_cursor"]})).json()
        assert [x["content"] for x in second["items"]] == [str(i) for i in range(25, 75)]
        last = (await authed_client.get(url, params={"before": second["older_cursor"]})).json()
        assert len(last["items"]) == 25 and last["older_cursor"] is None
        assert len(set(ids + [x["id"] for x in second["items"] + last["items"]])) == 125
        updates = (await authed_client.get(url, params={"after": message_cursor(rows[-1])})).json()
        assert [x["content"] for x in updates["items"]] == ["124", "Новое"]
        assert updates["older_cursor"] is None and not updates["has_more"]
        # Сервис контекста сохраняет полный набор, независимо от страницы UI.
        full = (await authed_client.get(f"/chats/{chat.id}/messages")).json()
        assert len(full) == 125

    @pytest.mark.parametrize(
        "params",
        [
            {"limit": 0},
            {"limit": 101},
            {"before": "broken"},
            {"after": "2026-01-01T00:00:00|00000000-0000-0000-0000-000000000001"},
            {"before": "a", "after": "b"},
        ],
    )
    async def test_invalid_cursor(
        self, params: dict[str, str | int], authed_client: AsyncClient
    ) -> None:
        chat_id = (await authed_client.post("/chats", json={"title": "Чат"})).json()["id"]
        response = await authed_client.get(f"/chats/{chat_id}/messages/page", params=params)
        assert response.status_code == 422

    async def test_history_window(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        now = datetime.now(UTC)
        chat = Chat(
            user_id=current_user.id,
            title="ЛС",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add_all([chat, connection])
        await db_session.flush()
        db_session.add_all(
            [
                ChatMessage(
                    chat_id=chat.id,
                    author="U2",
                    content="Архив",
                    created_at=now - timedelta(days=20),
                    received_at=now,
                ),
                ChatMessage(chat_id=chat.id, author="U2", content="Свежий", created_at=now),
            ]
        )
        await db_session.commit()
        url = f"/chats/{chat.id}/messages/page"
        page = (await authed_client.get(url)).json()
        assert [x["content"] for x in page["items"]] == ["Свежий"]
        connection.excluded_channel_ids = ["D1"]
        await db_session.commit()
        assert (await authed_client.get(url)).status_code == 404

    async def test_other_user(
        self, db_session: AsyncSession, admin_user: User, authed_client: AsyncClient
    ) -> None:
        chat = Chat(user_id=admin_user.id, title="Чужой чат")
        db_session.add(chat)
        await db_session.commit()
        assert (await authed_client.get(f"/chats/{chat.id}/messages/page")).status_code == 404

    async def test_refresh_loaded_messages(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        chat = Chat(user_id=current_user.id, title="Длинный чат")
        other = Chat(user_id=current_user.id, title="Другой чат")
        db_session.add_all([chat, other])
        await db_session.flush()
        now = datetime.now(UTC)
        old = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Старый текст",
            received_at=now - timedelta(hours=2),
        )
        removed = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Удаляемая строка",
            received_at=now - timedelta(hours=1),
        )
        latest = ChatMessage(chat_id=chat.id, author="U2", content="Последнее", received_at=now)
        foreign = ChatMessage(chat_id=other.id, author="U2", content="Секрет другого чата")
        db_session.add_all([old, removed, latest, foreign])
        await db_session.commit()
        deleted_id = removed.id
        old.content = "Исправленный текст"
        old.local_status = "idle"
        old.reactions = [{"name": "wave", "count": 2}]
        await db_session.delete(removed)
        await db_session.commit()
        response = await authed_client.get(
            f"/chats/{chat.id}/messages/page",
            params=[
                ("after", message_cursor(latest)),
                ("refresh_id", str(old.id)),
                ("refresh_id", str(old.id)),
                ("refresh_id", str(deleted_id)),
                ("refresh_id", str(foreign.id)),
            ],
        )
        assert response.status_code == 200
        page = response.json()
        assert [x["id"] for x in page["items"]] == [str(latest.id)]
        assert len(page["refreshed"]) == 1
        assert page["refreshed"][0]["content"] == "Исправленный текст"
        assert page["refreshed"][0]["local_status"] == "idle"
        assert page["refreshed"][0]["reactions"][0]["count"] == 2
        assert set(page["removed_ids"]) == {str(deleted_id), str(foreign.id)}
        assert page["history_days"] is None and page["history_cutoff"] is None

    async def test_history_policy_refresh(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.chat_direct_history_days = 15
        now = datetime.now(UTC)
        chat = Chat(
            user_id=current_user.id,
            title="ЛС",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(chat)
        await db_session.flush()
        old = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Архив",
            created_at=now - timedelta(days=10),
            received_at=now - timedelta(hours=1),
        )
        fresh = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Свежий",
            created_at=now - timedelta(days=2),
            received_at=now,
        )
        db_session.add_all([old, fresh])
        await db_session.commit()
        url = f"/chats/{chat.id}/messages/page"
        for days in [15, 3, 15, 1]:
            settings.chat_direct_history_days = days
            await db_session.commit()
            response = await authed_client.get(
                url, params=[("limit", "1"), ("refresh_id", str(old.id))]
            )
            assert response.status_code == 200
            page = response.json()
            assert page["history_days"] == days
            cutoff = datetime.fromisoformat(page["history_cutoff"])
            assert abs((cutoff - (datetime.now(UTC) - timedelta(days=days))).total_seconds()) < 2
            assert bool(page["older_cursor"]) == (days == 15)
            assert len(page["items"]) == (0 if days == 1 else 1)
            assert [x["id"] for x in page["refreshed"]] == ([str(old.id)] if days == 15 else [])
            assert page["removed_ids"] == ([] if days == 15 else [str(old.id)])

    @pytest.mark.parametrize("count", [1, 51])
    async def test_invalid_refresh_ids(self, count: int, authed_client: AsyncClient) -> None:
        chat_id = (await authed_client.post("/chats", json={"title": "Чат"})).json()["id"]
        identity = "not-a-uuid" if count == 1 else str(uuid.uuid4())
        response = await authed_client.get(
            f"/chats/{chat_id}/messages/page", params=[("refresh_id", identity)] * count
        )
        assert response.status_code == 422

    @pytest.mark.parametrize("slack", [False, True])
    async def test_unlimited_local_and_thread_history(
        self, slack: bool, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Архив",
            slack_team_id="T1" if slack else None,
            slack_channel_id="C1" if slack else None,
            slack_thread_ts="1.000001" if slack else None,
        )
        db_session.add(chat)
        await db_session.flush()
        message = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Старое сообщение",
            created_at=datetime.now(UTC) - timedelta(days=100),
        )
        db_session.add(message)
        await db_session.commit()
        page = (
            await authed_client.get(
                f"/chats/{chat.id}/messages/page", params={"refresh_id": str(message.id)}
            )
        ).json()
        assert page["history_days"] is None and page["history_cutoff"] is None
        assert page["items"][0]["id"] == str(message.id)
        assert page["refreshed"][0]["id"] == str(message.id)
        assert page["removed_ids"] == []
