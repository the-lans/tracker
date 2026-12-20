"""Скрытые личные чаты: API, упоминания, синхронизация и очистка истории."""

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services import chat_retention, chats
from services.chat_retention import purge_old_chats
from services.slack_events import _save_message, process_event
from services.slack_sync import _sync_contents
from tests.slack_history_support import historic_slack_clock as historic_slack_clock
from tests.test_slack_events import FakeSlack

BASE = datetime(2026, 12, 3, 10, tzinfo=UTC)


def timestamp(seconds: int) -> str:
    return f"{BASE.timestamp() + seconds:.6f}"


async def hidden_chat(db: AsyncSession, user: User) -> tuple[Chat, SlackConnection]:
    chat = Chat(
        id=uuid.uuid4(),
        user_id=user.id,
        title="Переписка",
        hidden=True,
        hidden_at=BASE,
        slack_team_id="T1",
        slack_channel_id="D1",
        slack_thread_ts="",
    )
    connection = SlackConnection(user_id=user.id, team_id="T1", slack_user_id="U1")
    db.add_all([chat, connection])
    await db.commit()
    return chat, connection


async def deliver(
    db: AsyncSession, connection: SlackConnection, event: dict[str, Any], *, history: bool = False
) -> None:
    await process_event(
        db=db,
        client=FakeSlack(),  # type: ignore[arg-type]
        connection=connection,
        payload={"event": event},
        from_history=history,
    )
    await db.commit()


def message(text: str, seconds: int = 1) -> dict[str, Any]:
    return {
        "type": "message",
        "channel": "D1",
        "channel_type": "im",
        "user": "U2",
        "ts": timestamp(seconds),
        "text": text,
    }


class TestChatVisibility:
    async def test_personal_visibility_api_and_idempotent_hide(
        self,
        db_session: AsyncSession,
        current_user: User,
        admin_user: User,
        authed_client: AsyncClient,
    ) -> None:
        created = (await authed_client.post("/chats", json={"title": "Личный чат"})).json()
        chat_id = created["id"]
        hidden = await authed_client.put(f"/chats/{chat_id}/visibility", json={"hidden": True})
        assert hidden.status_code == 200 and hidden.json()["hidden"]
        assert hidden.json()["updated_at"] == created["updated_at"]
        repeated = await authed_client.put(f"/chats/{chat_id}/visibility", json={"hidden": True})
        assert repeated.json()["hidden_at"] == hidden.json()["hidden_at"]
        assert (await authed_client.get("/chats")).json() == []
        assert (await authed_client.get("/chats", params={"search": "Личный"})).json() == []
        assert (
            len((await authed_client.get("/chats", params={"include_hidden": "true"})).json()) == 1
        )
        assert (await authed_client.get(f"/chats/{chat_id}")).json()["hidden"]
        restored = await authed_client.put(f"/chats/{chat_id}/visibility", json={"hidden": False})
        assert (
            not restored.json()["hidden"] and len((await authed_client.get("/chats")).json()) == 1
        )
        foreign = Chat(id=uuid.uuid4(), user_id=admin_user.id, title="Чужой чат")
        db_session.add(foreign)
        await db_session.commit()
        assert (
            await authed_client.put(f"/chats/{foreign.id}/visibility", json={"hidden": True})
        ).status_code == 404

    @pytest.mark.parametrize(
        "text,visible",
        [
            ("Обычное сообщение", True),
            ("<@U2> Ответь", True),
            ("<@U10> Привет", True),
            ("<!here> <!channel> <!everyone>", True),
            ("<@U1> Ответь", True),
            ("<@U1|старое имя>", True),
        ],
    )
    async def test_incoming_direct_message_restores(
        self,
        text: str,
        visible: bool,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        await deliver(db_session, connection, message(text))
        await db_session.refresh(chat)
        assert chat.hidden is not visible
        assert (
            len(
                (
                    await db_session.scalars(
                        sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id)
                    )
                ).all()
            )
            == 1
        )

    async def test_history_old_events_and_replayed_mentions_do_not_restore(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        await deliver(db_session, connection, message("<@U1> старое", -1))
        assert chat.hidden
        await deliver(db_session, connection, message("<@U1> история", -2), history=True)
        assert chat.hidden
        live = message("<@U1> новое", 2)
        await deliver(db_session, connection, live)
        assert not chat.hidden
        chat.hidden = True
        chat.hidden_at = BASE + timedelta(seconds=3)
        await db_session.commit()
        await deliver(db_session, connection, live)
        assert chat.hidden

    @pytest.mark.parametrize(
        "previous_text,visible", [("Без упоминания", True), ("<@U1> прежнее", False)]
    )
    async def test_only_first_mention_added_in_edit_restores(
        self,
        previous_text: str,
        visible: bool,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                author="U2",
                content=previous_text,
                slack_ts=timestamp(-10),
                slack_revision=Decimal(timestamp(-10)),
            )
        )
        await db_session.commit()
        event = {
            "type": "message",
            "subtype": "message_changed",
            "channel": "D1",
            "event_ts": timestamp(1),
            "previous_message": {"text": previous_text},
            "message": {**message("<@U1> теперь", -10), "edited": {"ts": timestamp(1)}},
        }
        await deliver(db_session, connection, event)
        await db_session.refresh(chat)
        assert chat.hidden is not visible

    async def test_stale_edit_and_edit_without_known_previous_content_do_not_restore(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                author="U2",
                content="Новее, без тега",
                slack_ts=timestamp(-10),
                slack_revision=Decimal(timestamp(3)),
            )
        )
        await db_session.commit()
        event = {
            "type": "message",
            "subtype": "message_changed",
            "channel": "D1",
            "event_ts": timestamp(1),
            "previous_message": {"text": "Старое"},
            "message": message("<@U1> устаревшее", -10),
        }
        await deliver(db_session, connection, event)
        assert chat.hidden
        event.pop("previous_message")
        event["message"] = message("<@U1> неизвестное", -20)
        await deliver(db_session, connection, event)
        assert chat.hidden

    async def test_history_discovery_restores_new_direct_message(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)

        class HistorySlack(FakeSlack):
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, str]]:
                return [{"id": "D1"}]

            async def messages(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return [message("<@U1> найдено синхронизацией", 10)]

            async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return [{**message("<@U1> поиск", 20), "channel": {"id": "D1", "is_im": True}}]

        await _sync_contents(db_session, HistorySlack(), connection, BASE)  # type: ignore[arg-type]
        await db_session.commit()
        await db_session.refresh(chat)
        assert not chat.hidden

    async def test_hidden_chat_state_survives_history_retention(
        self,
        db_session: AsyncSession,
        current_user: User,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat, _ = await hidden_chat(db_session, current_user)
        chat.updated_at = BASE - timedelta(days=200)
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                author="Я",
                content="Личная история",
                received_at=BASE - timedelta(days=200),
            )
        )
        await db_session.commit()
        monkeypatch.setattr(chat_retention, "project_root", lambda: tmp_path / "project")
        monkeypatch.setattr(chat_retention, "resolve_sessions_root", lambda: tmp_path / "sessions")
        monkeypatch.setattr(chat_retention, "chat_artifact_dir", lambda _: tmp_path / "files")
        await purge_old_chats(db_session, now=BASE)
        await db_session.refresh(chat)
        assert chat.hidden and chat.hidden_at == BASE
        assert not (
            await db_session.scalars(sa.select(ChatMessage).where(ChatMessage.chat_id == chat.id))
        ).all()

    async def test_reactions_do_not_reveal_chat(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        db_session.add(
            ChatMessage(
                chat_id=chat.id, author="U2", content="<@U1> до скрытия", slack_ts=timestamp(-1)
            )
        )
        await db_session.commit()

        class ReactionSlack(SlackClient):
            def __init__(self) -> None:
                pass

            async def call(
                self,
                method: str,
                data: Mapping[str, Any],
                *,
                sending: bool = False,
                form_post: bool = False,
            ) -> dict[str, Any]:
                if method == "emoji.list":
                    return {"emoji": {}}
                assert method == "reactions.get"
                return {
                    "type": "message",
                    "channel": "D1",
                    "message": {"ts": timestamp(-1), "reactions": [{"name": "eyes", "count": 1}]},
                }

        await process_event(
            db=db_session,
            client=ReactionSlack(),
            connection=connection,
            payload={
                "event": {
                    "type": "reaction_added",
                    "item": {"type": "message", "channel": "D1", "ts": timestamp(-1)},
                }
            },
        )
        await db_session.commit()
        await db_session.refresh(chat)
        assert chat.hidden

    async def test_edit_after_history_snapshot_can_still_reveal_chat(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        item = message("<@U1> добавлено в правке", -10)
        item["edited"] = {"ts": timestamp(1)}
        await deliver(db_session, connection, item, history=True)
        assert chat.hidden
        await deliver(
            db_session,
            connection,
            {
                "type": "message",
                "subtype": "message_changed",
                "channel": "D1",
                "event_ts": timestamp(1),
                "previous_message": {"text": "До правки без тега"},
                "message": item,
            },
        )
        assert not chat.hidden

    async def test_cleared_history_stays_removed(
        self,
        db_session: AsyncSession,
        current_user: User,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        thread = ""
        chat.slack_channel_id = "C1" if thread else "D1"
        chat.slack_thread_ts = thread
        chat.updated_at = BASE - timedelta(days=200)
        old = message("Старая переписка", -200 * 86400)
        old["channel"] = chat.slack_channel_id
        old["channel_type"] = "channel" if thread else "im"
        if thread:
            old["thread_ts"] = thread
        # Даже сообщение ровно на границе очистки не должно восстановиться.
        boundary = {**old, "ts": timestamp(-15 * 86400), "text": "На границе"}
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                author="U2",
                content=old["text"],
                slack_ts=old["ts"],
                created_at=BASE - timedelta(days=200),
            )
        )
        await db_session.commit()
        monkeypatch.setattr(chat_retention, "project_root", lambda: tmp_path / "project")
        monkeypatch.setattr(chat_retention, "resolve_sessions_root", lambda: tmp_path / "sessions")
        monkeypatch.setattr(chat_retention, "chat_artifact_dir", lambda _: tmp_path / "files")
        await purge_old_chats(db_session, now=BASE)
        await db_session.refresh(chat)
        assert chat.history_cleared_at == BASE - timedelta(days=15)
        before_sync = chat.updated_at
        old["files"] = [{"id": "F1", "name": "old.png", "url_private": "https://slack.com/old"}]

        class HistorySlack(FakeSlack):
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return []

            async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            async def messages(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return [old, boundary]

            async def download(self, *args: Any, **kwargs: Any) -> bytes:
                pytest.fail("Очищенное вложение не должно скачиваться повторно")

        client = HistorySlack()
        await _sync_contents(db_session, client, connection, BASE)  # type: ignore[arg-type]
        await db_session.commit()
        await db_session.refresh(chat)
        assert chat.updated_at == before_sync
        assert not await chats.list_messages(db_session, chat=chat)
        # Восстановление видимости не отменяет границу очистки.
        chat = await chats.set_visibility(
            db_session, user=current_user, chat_id=chat.id, hidden=False
        )
        await process_event(
            db=db_session,
            client=client,  # type: ignore[arg-type]
            connection=connection,
            payload={
                "event": {
                    "type": "message",
                    "subtype": "message_changed",
                    "channel": chat.slack_channel_id,
                    "event_ts": timestamp(10),
                    "message": {**old, "text": "Правка старого сообщения"},
                }
            },
        )
        await db_session.commit()
        assert not await chats.list_messages(db_session, chat=chat)
        new = {**old, "ts": timestamp(1), "text": "Новое сообщение", "files": []}
        await process_event(
            db=db_session,
            client=client,  # type: ignore[arg-type]
            connection=connection,
            payload={"event": new},
        )
        await db_session.commit()
        rows = await chats.list_messages(db_session, chat=chat)
        assert [row.content for row in rows] == ["Новое сообщение"]


class TestIncomingMessages:
    @pytest.mark.parametrize("history", [False, True])
    async def test_own_message(
        self, db_session: AsyncSession, current_user: User, history: bool
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        event = {**message("Собственное сообщение", 5), "user": "U1"}
        await deliver(db_session, connection, event, history=history)
        await db_session.refresh(chat)
        assert chat.hidden
        assert chat.unread_at is None

    @pytest.mark.parametrize("mention", [False, True])
    async def test_channel_mention(
        self, db_session: AsyncSession, current_user: User, mention: bool
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        chat.slack_channel_id = "C1"
        chat.slack_thread_ts = timestamp(-10)
        await db_session.commit()
        event = {
            **message("<@U1> Ответь" if mention else "Обычный ответ", 5),
            "channel": "C1",
            "channel_type": "channel",
            "thread_ts": timestamp(-10),
        }
        await deliver(db_session, connection, event)
        await db_session.refresh(chat)
        assert chat.hidden is not mention

    async def test_delayed_receipt(self, db_session: AsyncSession, current_user: User) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        chat.hidden = False
        chat.created_at = BASE - timedelta(days=1)
        chat.read_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
        await deliver(db_session, connection, message("Пришло с задержкой", 5))
        await db_session.refresh(chat)
        assert chat.read_at is not None and chat.unread_at is not None
        assert chat.unread_at > chat.read_at
        first_unread = chat.unread_at
        await deliver(db_session, connection, message("Пришло с задержкой", 5))
        await db_session.refresh(chat)
        assert chat.unread_at == first_unread

    async def test_first_edited_snapshot(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        chat, connection = await hidden_chat(db_session, current_user)
        chat.created_at = BASE - timedelta(days=1)
        await db_session.commit()
        item = {**message("Новое исправленное сообщение", 20), "edited": {"ts": timestamp(30)}}
        await _save_message(db=db_session, client=FakeSlack(), chat=chat, item=item)  # type: ignore[arg-type]
        await db_session.commit()
        await db_session.refresh(chat)
        assert not chat.hidden and chat.unread_at is not None
        await chats.set_visibility(db_session, user=current_user, chat_id=chat.id, hidden=True)
        item["text"] = "Ещё одна правка"
        item["edited"] = {"ts": timestamp(40)}
        await _save_message(db=db_session, client=FakeSlack(), chat=chat, item=item)  # type: ignore[arg-type]
        await db_session.commit()
        await db_session.refresh(chat)
        assert chat.hidden
