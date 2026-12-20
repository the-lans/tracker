"""Регрессии единой политики личной истории и исключений разговоров."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services import chat_generation, chat_history_policy, chats, slack_events, slack_sync
from services.errors import NotFoundError
from services.slack_preferences import conversation_choices
from services.slack_read_state import read_due
from services.system_settings import get_system_settings


class TestHistoryWindow:
    async def test_visibility_and_context(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        now = datetime.now(UTC)
        settings = await get_system_settings(db_session)
        settings.chat_direct_history_days = 15
        direct = Chat(
            user_id=current_user.id,
            title="Личное",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        thread = Chat(
            user_id=current_user.id,
            title="Тред",
            slack_team_id="T1",
            slack_channel_id="C1",
            slack_thread_ts="1",
        )
        db_session.add_all([direct, thread])
        await db_session.flush()
        old = ChatMessage(
            chat_id=direct.id,
            author="U1",
            content="давнееуникальное",
            slack_ts="1",
            created_at=now - timedelta(days=20),
        )
        recent = ChatMessage(
            chat_id=direct.id,
            author="U1",
            content="новое",
            slack_ts="2",
            created_at=now - timedelta(days=1),
        )
        threaded = ChatMessage(
            chat_id=thread.id,
            author="U1",
            content="старый тред",
            created_at=now - timedelta(days=100),
        )
        db_session.add_all([old, recent, threaded])
        await db_session.commit()
        assert [row.id for row in await chats.list_messages(db_session, chat=direct)] == [recent.id]
        assert (
            await chats.list_chats(db_session, user=current_user, search="давнееуникальное") == []
        )
        context = list(
            (
                await db_session.scalars(
                    chats.context_messages_query(
                        direct, history_cutoff=await chat_history_policy.direct_cutoff(db_session)
                    )
                )
            ).all()
        )
        assert [row.id for row in context] == [recent.id]
        assert [row.id for row in await chats.list_messages(db_session, chat=thread)] == [
            threaded.id
        ]
        assert await db_session.get(ChatMessage, old.id) is old
        settings.chat_direct_history_days = 30
        await db_session.commit()
        assert len(await chats.list_messages(db_session, chat=direct)) == 2
        assert await chats.list_chats(db_session, user=current_user, search="давнееуникальное") == [
            direct
        ]

    async def test_old_event_skipped(self, db_session: AsyncSession, current_user: User) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Личное",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(chat)
        await db_session.flush()
        item = {"ts": "100.000001", "user": "U2", "text": "поздняя правка", "files": [{"id": "F1"}]}
        assert not await slack_events._save_message(
            db=db_session,
            client=object(),  # type: ignore[arg-type]
            chat=chat,
            item=item,
        )
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(ChatMessage)) == 0

    async def test_recent_reply_to_old_root(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        now = datetime.now(UTC)
        old = f"{(now - timedelta(days=30)).timestamp():.6f}"
        recent = f"{(now - timedelta(hours=1)).timestamp():.6f}"

        class Slack:
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return [
                    {
                        "ts": recent,
                        "permalink": f"https://example.slack.com/archives/D1/p123?thread_ts={old}",
                    }
                ]

            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                if thread_ts is None:
                    assert oldest is not None
                    return []
                return [
                    {"ts": old, "text": "старый корень"},
                    {"ts": recent, "thread_ts": old, "text": "новый ответ"},
                ]

        history = await slack_events.direct_history(
            Slack(),  # type: ignore[arg-type]
            "D1",
            oldest=str((await chat_history_policy.direct_cutoff(db_session)).timestamp()),
            include_older_threads=True,
        )
        assert [item["text"] for item in history] == ["новый ответ"]

    async def test_first_sync_window(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        now = datetime.now(UTC)
        captured: list[float] = []

        class Slack:
            async def direct_conversations(self) -> list[dict[str, Any]]:
                return [{"id": "D1", "user": "U2"}]

            async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def messages(self, channel: str, **kwargs: Any) -> list[dict[str, Any]]:
                captured.append(float(kwargs["oldest"]))
                return [
                    {
                        "ts": str((now - timedelta(days=5)).timestamp()),
                        "user": "U2",
                        "text": "Пять дней назад",
                    }
                ]

        await slack_sync._sync_contents(db_session, Slack(), connection, now)  # type: ignore[arg-type]
        assert captured and all(
            abs(oldest - (now - timedelta(days=15)).timestamp()) < 2 for oldest in captured
        )
        assert await db_session.scalar(sa.select(ChatMessage.content)) == "Пять дней назад"


class TestExclusions:
    async def test_conversation_scope(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            excluded_channel_ids=["D1", "C1"],
        )
        blocked = Chat(
            user_id=current_user.id,
            title="Бот",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        allowed = Chat(
            user_id=current_user.id,
            title="Разрешённый",
            slack_team_id="T1",
            slack_channel_id="C2",
            slack_thread_ts="1",
        )
        db_session.add_all([connection, blocked, allowed])
        await db_session.flush()
        db_session.add(ChatMessage(chat_id=blocked.id, author="B1", content="секрет"))
        db_session.add(ChatMessage(chat_id=allowed.id, author="B1", content="тот же бот"))
        await db_session.commit()
        assert await chats.list_chats(db_session, user=current_user, search="") == [allowed]
        assert await chats.list_messages(db_session, chat=blocked) == []
        with pytest.raises(NotFoundError):
            await chats.get_chat(db_session, user=current_user, chat_id=blocked.id)

        class NoSlack:
            def __getattr__(self, name: str) -> Any:
                raise AssertionError(f"Slack must not be called: {name}")

        await slack_events.process_event(
            db=db_session,
            client=NoSlack(),  # type: ignore[arg-type]
            connection=connection,
            payload={
                "event": {
                    "type": "message",
                    "channel": "C1",
                    "user": "U2",
                    "ts": str(datetime.now(UTC).timestamp()),
                    "text": "<@U1>",
                }
            },
        )
        assert [m.content for m in await chats.list_messages(db_session, chat=allowed)] == [
            "тот же бот"
        ]
        # Другое workspace того же пользователя не затрагивается.
        other = Chat(
            user_id=current_user.id,
            title="Другой workspace",
            slack_team_id="T2",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(other)
        await db_session.commit()
        assert await chats.get_chat(db_session, user=current_user, chat_id=other.id) is other
        connection.excluded_channel_ids = []
        await db_session.commit()
        assert len(await chats.list_messages(db_session, chat=blocked)) == 1

    async def test_profile_validation(
        self, authed_client: AsyncClient, db_session: AsyncSession, current_user: User
    ) -> None:
        # Авторизованный клиент из общей фикстуры.
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            unavailable_reads={
                "D1:": {
                    "channel_id": "D1",
                    "thread_ts": "",
                    "code": "channel_not_found",
                    "retry_at": datetime.now(UTC).isoformat(),
                }
            },
        )
        chat = Chat(
            user_id=current_user.id,
            title="Бот",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add_all([connection, chat])
        await db_session.commit()
        response = await authed_client.put(
            "/profile/slack/exclusions", json={"channel_ids": ["D1", "D1"]}
        )
        assert response.status_code == 200
        assert response.json()["excluded_channel_ids"] == ["D1"]
        assert response.json()["unavailable_conversations"] == []
        response = await authed_client.get(f"/chats/{chat.id}")
        assert response.status_code == 404
        response = await authed_client.put(
            "/profile/slack/exclusions", json={"channel_ids": ["bad id"]}
        )
        assert response.status_code == 422

    async def test_cached_names(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(
            user_id=current_user.id, team_id="T1", slack_user_id="U1", excluded_channel_ids=["D404"]
        )
        db_session.add(connection)
        await db_session.commit()

        class Slack(SlackClient):
            calls = 0

            def __init__(self) -> None:
                pass

            async def conversations(self, *, types: str) -> list[dict[str, Any]]:
                return [{"id": "D1", "user": "U2"}, {"id": "C1", "name": "deploy-backend"}]

            async def call(
                self,
                method: str,
                data: Mapping[str, Any],
                *,
                sending: bool = False,
                form_post: bool = False,
            ) -> dict[str, Any]:
                self.calls += 1
                return {"user": {"id": "U2", "profile": {"display_name": "Deploy Bot"}}}

        client = Slack()
        choices = await conversation_choices(db_session, client, connection=connection)
        assert {item["id"]: item["name"] for item in choices} == {
            "D1": "Deploy Bot",
            "C1": "#deploy-backend",
            "D404": "D404",
        }
        await conversation_choices(db_session, client, connection=connection)
        assert client.calls == 1


class TestReadAvailability:
    async def test_retry_state(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        result = slack_sync.SyncResult()
        async with slack_sync._sync_item(db_session, result, connection, "D1"):
            raise SlackError("channel_not_found")
        assert result.skipped == 1
        assert not read_due(connection, "D1")
        assert "D1" in (result.warning or "")
        entries = dict(connection.unavailable_reads)
        entries["D1:"] = {
            **entries["D1:"],
            "retry_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        }
        connection.unavailable_reads = entries
        await db_session.commit()
        assert read_due(connection, "D1")
        async with slack_sync._sync_item(db_session, result, connection, "D1"):
            pass
        assert connection.unavailable_reads == {}
        assert result.processed == 1

    async def test_access_restored(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        now = datetime.now(UTC)

        class Slack:
            calls = 0
            unavailable = True

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return [{"id": "D1", "user": "USLACKBOT"}]

            async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def messages(self, channel: str, **kwargs: Any) -> list[dict[str, Any]]:
                self.calls += 1
                if self.unavailable:
                    raise SlackError("channel_not_found")
                return [
                    {
                        "ts": str((now - timedelta(hours=2)).timestamp()),
                        "user": "U2",
                        "text": "Восстановлено",
                    }
                ]

            async def call(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                raise AssertionError("No metadata lookup in process_event")

        client = Slack()
        first = await slack_sync._sync_contents(db_session, client, connection, now)  # type: ignore[arg-type]
        assert first.skipped == 1 and client.calls == 1
        second = await slack_sync._sync_contents(db_session, client, connection, now)  # type: ignore[arg-type]
        assert second.warning is None and client.calls == 1
        entry = connection.unavailable_reads["D1:"]
        connection.unavailable_reads = {
            "D1:": {**entry, "retry_at": (now - timedelta(days=1)).isoformat()}
        }
        await db_session.commit()
        client.unavailable = False
        third = await slack_sync._sync_contents(db_session, client, connection, now)  # type: ignore[arg-type]
        assert third.processed >= 1 and not connection.unavailable_reads
        assert await db_session.scalar(sa.select(ChatMessage.content)) == "Восстановлено"


class TestContextLifetime:
    async def test_legacy_session_reset(
        self, db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def admitted() -> None:
            pass

        monkeypatch.setattr(chat_generation, "ensure_not_in_maintenance", admitted)
        chat = Chat(
            user_id=current_user.id,
            title="Личное",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
            session_id="old-session",
            session_system_prompt="old-system",
        )
        db_session.add(chat)
        await db_session.commit()
        await chat_generation.queue_generation(db_session, user=current_user, chat_id=chat.id)
        assert chat.session_id is None
        assert chat.session_system_prompt is None
        assert chat.generation_status == "queued"

    async def test_expiry_and_setting_change(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Личное",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(chat)
        await db_session.flush()
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                author="U2",
                content="Вчера",
                created_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        await db_session.commit()
        await chat_history_policy.prepare_direct_session(db_session, chat)
        chat.session_id = "valid-session"
        await chat_history_policy.prepare_direct_session(db_session, chat)
        assert chat.session_id == "valid-session"
        assert chat.session_history_expires_at is not None
        chat.session_history_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await chat_history_policy.prepare_direct_session(db_session, chat)
        assert chat.session_id is None
        chat.session_id = "another-session"
        settings = await get_system_settings(db_session)
        settings.chat_direct_history_days = 7
        await db_session.flush()
        await chat_history_policy.prepare_direct_session(db_session, chat)
        assert chat.session_id is None
        assert chat.session_history_days == 7

    async def test_late_import_expiry(self, db_session: AsyncSession, current_user: User) -> None:
        chat = Chat(
            user_id=current_user.id,
            title="Личное",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add(chat)
        await db_session.commit()
        await chat_history_policy.prepare_direct_session(db_session, chat)
        assert chat.session_history_expires_at is None
        # История поступила после подготовки; пока выполнялся ответ, граница уже прошла.
        delivered = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Импортированное",
            created_at=datetime.now(UTC) - timedelta(days=16),
        )
        chat_history_policy.remember_direct_context(chat, [delivered])
        assert chat.session_history_expires_at is not None
        assert chat.session_history_expires_at < datetime.now(UTC)
        chat.session_id = "session-with-imported-message"
        await chat_history_policy.prepare_direct_session(db_session, chat)
        assert chat.session_id is None
