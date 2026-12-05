"""Восстановление только снятых исключений без отката общего курсора Slack."""

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackClient, SlackError
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services.slack_preferences import complete_backfill, update_exclusions
from services.slack_sync import _sync_contents


class BackfillSlack:
    def __init__(self) -> None:
        self.timestamp = str((datetime.now(UTC) - timedelta(days=2)).timestamp())
        self.searches: list[tuple[str, str, str | None]] = []
        self.fails = False

    async def direct_conversations(self) -> list[dict[str, Any]]:
        return []

    async def search_mentions(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        # Общий курсор уже прошёл это упоминание.
        return [self.match("C1")]

    def match(self, channel: str) -> dict[str, Any]:
        return {
            "ts": self.timestamp,
            "user": "U2",
            "text": "<@U1> Вопрос",
            "channel": {"id": channel},
        }

    async def search_conversation(
        self, channel: str, *, after_date: str, mention_user_id: str | None = None
    ) -> list[dict[str, Any]]:
        self.searches.append((channel, after_date, mention_user_id))
        if self.fails:
            raise SlackError("internal_error", transient=True)
        return [] if channel.startswith("D") else [self.match(channel)]

    async def messages(self, channel: str, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "ts": self.timestamp,
                "user": "U2",
                "text": "<@U1> Вопрос",
                "reactions": [{"name": "wave", "count": 2}],
            }
        ]


class TestChannelBackfill:
    async def test_restored_channel(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        now = datetime.now(UTC)
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            excluded_channel_ids=["C1", "C2"],
            last_sync_at=now,
        )
        db_session.add(connection)
        await db_session.commit()
        response = await authed_client.put(
            "/profile/slack/exclusions", json={"channel_ids": ["C2"]}
        )
        assert response.status_code == 200
        await db_session.refresh(connection)
        assert set(connection.channel_backfill) == {"C1"}
        assert connection.last_sync_at == now
        client = BackfillSlack()
        await _sync_contents(db_session, cast(SlackClient, client), connection, now)
        assert client.searches == [("C1", "1970-01-01", "U1")]
        assert await db_session.scalar(sa.select(Chat.slack_channel_id)) == "C1"
        assert await db_session.scalar(sa.select(ChatMessage.content)) == "<@U1> Вопрос"
        assert connection.channel_backfill == {}
        assert connection.excluded_channel_ids == ["C2"]
        assert connection.last_sync_at == now

    async def test_retry_and_replay(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            channel_backfill={"C1": "request"},
        )
        db_session.add(connection)
        await db_session.commit()
        client = BackfillSlack()
        client.fails = True
        result = await _sync_contents(
            db_session, cast(SlackClient, client), connection, datetime.now(UTC)
        )
        assert result.transient == 1 and connection.channel_backfill == {"C1": "request"}
        client.fails = False
        await _sync_contents(db_session, cast(SlackClient, client), connection, datetime.now(UTC))
        assert connection.channel_backfill == {}
        await _sync_contents(db_session, cast(SlackClient, client), connection, datetime.now(UTC))
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(Chat)) == 1
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(ChatMessage)) == 1

    @pytest.mark.parametrize("replaced", [False, True])
    async def test_newer_request_preserved(
        self, db_session: AsyncSession, current_user: User, replaced: bool
    ) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            channel_backfill={"C1": "new" if replaced else "old", "C2": "another"},
        )
        db_session.add(connection)
        await db_session.commit()
        await complete_backfill(db_session, connection=connection, channel="C1", token="old")
        await db_session.commit()
        expected = {"C1": "new", "C2": "another"} if replaced else {"C2": "another"}
        assert connection.channel_backfill == expected

    async def test_reexclude_cancels_request(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            channel_backfill={"C1": "old", "C2": "another"},
        )
        db_session.add(connection)
        await db_session.commit()
        await update_exclusions(db_session, connection=connection, channel_ids=["C1"])
        assert connection.channel_backfill == {"C2": "another"}
        client = BackfillSlack()
        await _sync_contents(db_session, cast(SlackClient, client), connection, datetime.now(UTC))
        assert all(channel != "C1" for channel, _, _ in client.searches)

    async def test_unlisted_dm(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            channel_backfill={"D1": "request"},
        )
        db_session.add(connection)
        await db_session.commit()
        client = BackfillSlack()
        await _sync_contents(db_session, cast(SlackClient, client), connection, datetime.now(UTC))
        assert await db_session.scalar(sa.select(Chat.slack_channel_id)) == "D1"
        assert connection.channel_backfill == {}
        assert client.searches and all(after != "1970-01-01" for _, after, _ in client.searches)

    async def test_dm_retry_preserved(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            channel_backfill={"D1": "request"},
        )
        db_session.add(connection)
        await db_session.commit()

        class Slack(BackfillSlack):
            async def messages(self, channel: str, **kwargs: Any) -> list[dict[str, Any]]:
                raise SlackError("internal_error", transient=True)

        client = Slack()
        result = await _sync_contents(
            db_session, cast(SlackClient, client), connection, datetime.now(UTC)
        )
        assert result.transient == 1 and connection.channel_backfill == {"D1": "request"}
        assert client.searches == []

    async def test_unavailable_thread(self, db_session: AsyncSession, current_user: User) -> None:
        connection = SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            channel_backfill={"C1": "request"},
        )
        db_session.add(connection)
        await db_session.commit()
        good_ts = str((datetime.now(UTC) - timedelta(days=1)).timestamp())

        class Slack(BackfillSlack):
            async def search_conversation(
                self, channel: str, *, after_date: str, mention_user_id: str | None = None
            ) -> list[dict[str, Any]]:
                self.searches.append((channel, after_date, mention_user_id))
                return [self.match(channel), {**self.match(channel), "ts": good_ts}]

            async def messages(self, channel: str, **kwargs: Any) -> list[dict[str, Any]]:
                if kwargs.get("thread_ts") == self.timestamp:
                    raise SlackError("thread_not_found")
                return [{"ts": good_ts, "user": "U2", "text": "<@U1> Доступный тред"}]

        client = Slack()
        result = await _sync_contents(
            db_session, cast(SlackClient, client), connection, datetime.now(UTC)
        )
        assert result.skipped == 1
        assert await db_session.scalar(sa.select(Chat.slack_thread_ts)) == good_ts
        assert connection.channel_backfill == {"C1": "request"}
        assert len(client.searches) == 1
        # Известная недоступность не запускает повторный полный поиск до срока проверки.
        await _sync_contents(db_session, cast(SlackClient, client), connection, datetime.now(UTC))
        assert len(client.searches) == 1
