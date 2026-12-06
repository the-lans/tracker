"""Восстановление синхронизации Slack после ошибки."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError, SlackIdentity
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services import slack_sync
from services.slack_errors import SlackReadIssue
from services.slack_events import DirectHistory, direct_history
from tests.slack_history_support import historic_slack_clock as historic_slack_clock
from tests.test_plan_mode import _non_closing_session_factory


async def test_failed_sync_releases_claim_and_preserves_cursor(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()
    await db_session.refresh(connection)
    cursor = connection.last_sync_at
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    monkeypatch.setattr(
        slack_sync, "async_session_factory", _non_closing_session_factory(db_session)
    )

    with pytest.raises(RuntimeError, match="Токен Slack не настроен"):
        await slack_sync.sync_connection(current_user.id)

    await db_session.refresh(connection)
    assert connection.sync_started_at is None
    assert connection.last_sync_at == cursor
    assert connection.sync_error == "Токен Slack не настроен"


async def test_sync_recovers_direct_messages_mentions_and_thread_edits(
    db_session: AsyncSession, current_user: User
) -> None:
    connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
    db_session.add(connection)
    await db_session.commit()

    class Slack:
        async def search_conversation(
            self, channel: str, *, after_date: str
        ) -> list[dict[str, Any]]:
            return []

        edited = False
        missing = False

        async def direct_conversations(self) -> list[dict[str, Any]]:
            return [{"id": "D1", "is_im": True}]

        async def search_mentions(self, user_id: str, *, after_date: str) -> list[dict[str, Any]]:
            return [
                {"channel": {"id": "C1"}, "user": "U2", "ts": "100.000001", "text": "<@U1> вопрос"}
            ]

        async def messages(
            self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
        ) -> list[dict[str, Any]]:
            if channel == "D1":
                return [{"ts": "101.000001", "user": "U2", "text": "Личное"}]
            result: list[dict[str, Any]] = [
                {"ts": "100.000001", "user": "U2", "text": "<@U1> вопрос"},
                {
                    "ts": "100.000002",
                    "user": "U3",
                    "thread_ts": "100.000001",
                    "text": "Исправлено" if self.edited else "Ответ",
                },
            ]
            if self.edited:
                result[1]["edited"] = {"ts": "103.000001"}
            if self.missing:
                return result[:1]
            return result

    client = Slack()
    since = datetime.fromtimestamp(0, UTC)
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    chats = list((await db_session.scalars(sa.select(Chat))).all())
    assert {chat.slack_channel_id for chat in chats} == {"D1", "C1"}
    client.edited = True
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    reply = await db_session.scalar(
        sa.select(ChatMessage).where(ChatMessage.slack_ts == "100.000002")
    )
    assert reply is not None and reply.content == "Исправлено"
    client.missing = True
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    await db_session.refresh(reply)
    assert reply.deleted and reply.content == "Сообщение недоступно в Slack"
    client.missing = False
    await slack_sync._sync_contents(db_session, client, connection, since)  # type: ignore[arg-type]
    await db_session.refresh(reply)
    assert not reply.deleted and reply.content == "Исправлено"


class TestSyncResilience:
    @pytest.mark.parametrize("code,transient", [("channel_not_found", False), ("timeout", True)])
    async def test_unavailable_dialog(
        self, *, db_session: AsyncSession, current_user: User, code: str, transient: bool
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()

        class Slack:
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return [{"id": "D1"}, {"id": "D2"}, {"id": "D3"}]

            async def search_mentions(
                self, user_id: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return [
                    {
                        "channel": {"id": "C1"},
                        "user": "U2",
                        "ts": "104.000001",
                        "text": "<@U1> вопрос",
                    }
                ]

            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                if channel == "D2":
                    raise SlackError(code, transient=transient)
                return [{"ts": "104.000001", "user": "U2", "text": "<@U1> вопрос"}]

        result = await slack_sync._sync_contents(
            db_session, cast(SlackClient, Slack()), connection, datetime.fromtimestamp(0, UTC)
        )
        chats = list((await db_session.scalars(sa.select(Chat))).all())
        assert {chat.slack_channel_id for chat in chats} == {"D1", "D3", "C1"}
        assert result.transient == int(transient)
        assert result.skipped == int(not transient)
        assert result.warning
        assert "D2" in result.warning and code in result.warning

    async def test_initial_thread_rollback(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()

        class Slack:
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return []

            async def search_mentions(
                self, user_id: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return [
                    {
                        "channel": {"id": "C1"},
                        "user": "U2",
                        "ts": "104.000001",
                        "text": "<@U1> вопрос",
                    }
                ]

            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                raise SlackError("thread_not_found")

        result = await slack_sync._sync_contents(
            db_session, cast(SlackClient, Slack()), connection, datetime.fromtimestamp(0, UTC)
        )
        assert result.skipped == 1
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(Chat)) == 0

    @pytest.mark.parametrize("code", ["missing_scope", "invalid_auth"])
    async def test_global_error(
        self, *, db_session: AsyncSession, current_user: User, code: str
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        with pytest.raises(SlackError):
            async with slack_sync._sync_item(db_session, slack_sync.SyncResult(), connection, "D1"):
                raise SlackError(code)

    @pytest.mark.parametrize("transient", [False, True])
    async def test_cursor_policy(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
        transient: bool,
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()
        await db_session.refresh(connection)
        before = connection.last_sync_at
        monkeypatch.setenv("SLACK_USER_TOKEN", "test")
        monkeypatch.setattr(
            slack_sync, "async_session_factory", _non_closing_session_factory(db_session)
        )

        class Client:
            async def identity(self) -> SlackIdentity:
                return SlackIdentity(team_id="T1", user_id="U1")

        @asynccontextmanager
        async def open_client(token: str) -> AsyncIterator[Client]:
            yield Client()

        result = slack_sync.SyncResult(
            processed=2, skipped=0 if transient else 1, transient=int(transient)
        )

        async def contents(*args: Any) -> slack_sync.SyncResult:
            return result

        async def metadata(*args: Any, **kwargs: Any) -> None:
            pass

        monkeypatch.setattr(slack_sync, "open_slack_client", open_client)
        monkeypatch.setattr(slack_sync, "_sync_contents", contents)
        monkeypatch.setattr(slack_sync, "refresh_chat_metadata", metadata)
        await slack_sync.sync_connection(current_user.id)
        await db_session.refresh(connection)
        assert (connection.last_sync_at == before) == transient
        assert (
            connection.sync_warning
            and connection.sync_error is None
            and connection.sync_started_at is None
        )
        result.skipped = result.transient = 0
        await slack_sync.sync_connection(current_user.id)
        await db_session.refresh(connection)
        assert connection.sync_warning is None

    async def test_incomplete_history(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        chat = Chat(
            user_id=current_user.id,
            title="История",
            slack_team_id="T1",
            slack_channel_id="C1",
            slack_thread_ts="100.000001",
        )
        db_session.add_all([connection, chat])
        await db_session.flush()
        message = ChatMessage(
            chat_id=chat.id, author="U2", content="Сохранённый ответ", slack_ts="100.000002"
        )
        db_session.add(message)
        await db_session.commit()
        message_id = message.id

        class Slack:
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return []

            async def search_mentions(
                self, user_id: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                raise SlackError("некорректный курсор страниц")

        with pytest.raises(SlackError):
            await slack_sync._sync_contents(
                db_session, cast(SlackClient, Slack()), connection, datetime.fromtimestamp(0, UTC)
            )
        saved = await db_session.get(ChatMessage, message_id, populate_existing=True)
        assert saved is not None and not saved.deleted and saved.content == "Сохранённый ответ"

    async def test_unavailable_dm_thread(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        chat = Chat(
            user_id=current_user.id,
            title="ЛС",
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
        )
        db_session.add_all([connection, chat])
        await db_session.flush()
        saved = ChatMessage(
            chat_id=chat.id, author="U2", content="Ответ в недоступном треде", slack_ts="100.000002"
        )
        db_session.add(saved)
        await db_session.commit()
        saved_id = saved.id

        class Slack:
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return [{"id": "D1"}]

            async def search_mentions(
                self, user_id: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return []

            async def message_snapshot(self, *, channel: str, timestamp: str) -> dict[str, Any]:
                result = await self.call(
                    "reactions.get", {"channel": channel, "timestamp": timestamp}
                )
                return cast(dict[str, Any], result["message"])

            async def call(self, method: str, data: dict[str, Any]) -> dict[str, Any]:
                assert method == "reactions.get"
                return {
                    "type": "message",
                    "channel": "D1",
                    "message": {"ts": data["timestamp"], "text": "Ответ в недоступном треде"},
                }

            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                if thread_ts:
                    raise SlackError("thread_not_found")
                return [
                    {"ts": "100.000001", "text": "Корень", "user": "U2", "reply_count": 1},
                    {"ts": "101.000001", "text": "Новое сообщение", "user": "U2"},
                ]

        result = await slack_sync._sync_contents(
            db_session, cast(SlackClient, Slack()), connection, datetime.fromtimestamp(0, UTC)
        )
        loaded = await db_session.get(ChatMessage, saved_id, populate_existing=True)
        assert (
            loaded is not None
            and not loaded.deleted
            and loaded.content == "Ответ в недоступном треде"
        )
        assert (
            await db_session.scalar(
                sa.select(ChatMessage.content).where(
                    ChatMessage.chat_id == chat.id, ChatMessage.slack_ts == "101.000001"
                )
            )
            == "Новое сообщение"
        )
        assert result.skipped > 0
        assert result.warning and "D1 · тред 100.000001" in result.warning
        assert "thread_not_found" in result.warning

    @pytest.mark.parametrize("code", ["internal_error", "request_timeout"])
    async def test_transient_body_error(
        self, *, db_session: AsyncSession, current_user: User, code: str
    ) -> None:
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add(connection)
        await db_session.commit()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("conversations.list"):
                body: dict[str, Any] = {"ok": True, "channels": [{"id": "D1"}, {"id": "D2"}]}
            elif request.url.path.endswith("search.messages"):
                body = {"ok": True, "messages": {"matches": [], "paging": {"pages": 1}}}
            elif request.url.params.get("channel") == "D1":
                body = {"ok": False, "error": code}
            else:
                body = {
                    "ok": True,
                    "messages": [{"ts": "100.000001", "user": "U2", "text": "Новое сообщение"}],
                }
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            result = await slack_sync._sync_contents(
                db_session,
                SlackClient(token="token", http_client=http),
                connection,
                datetime.fromtimestamp(0, UTC),
            )
        assert result.transient == 1
        assert result.skipped == 0
        chat = await db_session.scalar(sa.select(Chat).where(Chat.slack_channel_id == "D2"))
        assert chat is not None
        assert (
            await db_session.scalar(
                sa.select(ChatMessage.content).where(ChatMessage.chat_id == chat.id)
            )
            == "Новое сообщение"
        )


class TestDirectHistoryWindow:
    async def test_recent_replies_survive(
        self,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:

        now = datetime.now(UTC)
        root_ts = f"{(now - timedelta(days=20)).timestamp():.6f}"
        reply_ts = f"{(now - timedelta(days=1)).timestamp():.6f}"
        cutoff = now - timedelta(days=15)
        chat = Chat(
            id=uuid.uuid4(),
            user_id=current_user.id,
            title="ЛС",
            hidden=True,
            slack_team_id="T1",
            slack_channel_id="D1",
            slack_thread_ts="",
            history_cleared_at=cutoff,
        )
        connection = SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1")
        db_session.add_all([chat, connection])
        await db_session.flush()
        row = ChatMessage(
            chat_id=chat.id,
            author="U2",
            content="Вчерашний ответ",
            slack_ts=reply_ts,
            created_at=now - timedelta(days=1),
        )
        db_session.add(row)
        await db_session.commit()
        requests: list[tuple[str | None, str | None]] = []

        class Slack:
            async def search_conversation(
                self, channel: str, *, after_date: str
            ) -> list[dict[str, Any]]:
                return [{"ts": reply_ts, "thread_ts": root_ts}]

            async def direct_conversations(self) -> list[dict[str, Any]]:
                return []

            async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            async def messages(
                self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
            ) -> list[dict[str, Any]]:
                requests.append((thread_ts, oldest))
                root = {
                    "ts": root_ts,
                    "user": "U2",
                    "text": "Старый корень",
                    "reply_count": 1,
                    "latest_reply": reply_ts,
                }
                if thread_ts:
                    return [
                        root,
                        {
                            "ts": reply_ts,
                            "user": "U2",
                            "text": "Вчерашний ответ",
                            "thread_ts": root_ts,
                        },
                    ]
                return [] if oldest else [root]

        client = cast(SlackClient, Slack())
        await slack_sync._sync_contents(db_session, client, connection, now)
        await db_session.refresh(row)
        assert not row.deleted and row.content == "Вчерашний ответ"
        assert (
            await db_session.scalar(
                sa.select(ChatMessage.id).where(ChatMessage.slack_ts == root_ts)
            )
            is None
        )
        assert (root_ts, f"{cutoff.timestamp():.6f}") in requests
        history = await direct_history(
            client, "D1", oldest=f"{cutoff.timestamp():.6f}", include_older_threads=True
        )
        assert [item["ts"] for item in history] == [reply_ts]


class TestSyncWarning:
    def test_details_are_deduplicated(self) -> None:
        issue = SlackReadIssue("D1", "channel_not_found")
        result = slack_sync.SyncResult(processed=77, skipped=2, issues=[issue, issue])
        assert result.warning
        assert result.warning.count("D1:") == 1
        assert "недоступно: 2" in result.warning
        assert "channel_not_found" in result.warning
        assert "не найден или недоступен" in result.warning

    def test_empty_history_does_not_share_issues(self) -> None:
        first = DirectHistory()
        first.issues.append(SlackReadIssue("D1", "thread_not_found", "100.000001"))
        assert first.skipped_threads == 1
        assert DirectHistory().skipped_threads == 0
