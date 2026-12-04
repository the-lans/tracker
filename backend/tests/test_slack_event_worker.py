"""Восстановление очереди не должно отдавать новую попытку старому воркеру."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackError, SlackIdentity
from db.models.chats import SlackConnection, SlackEvent
from db.models.users import User
from tasks import slack
from tests.test_plan_mode import _non_closing_session_factory


@pytest.mark.parametrize("old_worker_fails", [False, True])
async def test_old_worker_cannot_finish_or_requeue_new_attempt(
    old_worker_fails: bool,
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add_all(
        [
            SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1"),
            SlackEvent(event_id="Ev1", team_id="T1", payload={}, status="queued"),
        ]
    )
    await db_session.commit()
    monkeypatch.setenv("SLACK_USER_TOKEN", "test")
    monkeypatch.setattr(slack, "async_session_factory", _non_closing_session_factory(db_session))
    new_started = datetime.now(UTC) + timedelta(seconds=1)

    class Client:
        async def identity(self) -> SlackIdentity:
            return SlackIdentity(team_id="T1", user_id="U1")

    @asynccontextmanager
    async def open_client(_token: str) -> AsyncIterator[Client]:
        yield Client()

    async def process(db: AsyncSession, *args: Any, **kwargs: Any) -> None:
        await db.execute(
            sa.update(SlackEvent)
            .where(SlackEvent.event_id == "Ev1")
            .values(status="processing", processing_at=new_started)
        )
        await db.commit()
        if old_worker_fails:
            raise RuntimeError("worker failed")

    monkeypatch.setattr(slack, "open_slack_client", open_client)
    monkeypatch.setattr(slack, "process_event", process)
    if old_worker_fails:
        with pytest.raises(RuntimeError, match="worker failed"):
            await slack._process("Ev1")
    else:
        await slack._process("Ev1")
    event = await db_session.get(SlackEvent, "Ev1", populate_existing=True)
    assert event is not None and event.status == "processing" and event.processing_at == new_started


class TestEventRetries:
    @pytest.mark.parametrize(
        "attempts,code,expected",
        [
            (0, "timeout", "queued"),
            (5, "timeout", "failed"),
            (0, "invalid_auth", "failed"),
            (0, "channel_not_found", "done"),
        ],
    )
    async def test_event_attempt_budget(
        self,
        *,
        attempts: int,
        code: str,
        expected: str,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1"))
        db_session.add(SlackEvent(event_id="budget", team_id="T1", payload={}, attempts=attempts))
        await db_session.commit()
        monkeypatch.setenv("SLACK_USER_TOKEN", "test")
        monkeypatch.setattr(
            slack, "async_session_factory", _non_closing_session_factory(db_session)
        )

        class Client:
            async def identity(self) -> SlackIdentity:
                raise SlackError(code, transient=code == "timeout", retry_after=600)

        @asynccontextmanager
        async def open_client(_token: str) -> AsyncIterator[Client]:
            yield Client()

        monkeypatch.setattr(slack, "open_slack_client", open_client)
        if expected == "done":
            await slack._process("budget")
        else:
            with pytest.raises(SlackError):
                await slack._process("budget")
        event = await db_session.get(SlackEvent, "budget", populate_existing=True)
        assert event is not None and event.status == expected and event.attempts == attempts + 1
        if expected == "queued":
            assert event.next_retry_at and event.next_retry_at > datetime.now(UTC) + timedelta(
                seconds=590
            )
            await slack._process("budget")
            await db_session.refresh(event)
            assert event.attempts == attempts + 1
        else:
            assert event.next_retry_at is None

    async def test_recovery_fairness(
        self, *, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        for index in range(200):
            db_session.add(
                SlackEvent(
                    event_id=f"old-{index}", team_id="T1", payload={}, status="queued", attempts=6
                )
            )
        db_session.add_all(
            [
                SlackEvent(event_id="new", team_id="T1", payload={}),
                SlackEvent(
                    event_id="future",
                    team_id="T1",
                    payload={},
                    next_retry_at=datetime.now(UTC) + timedelta(hours=1),
                ),
                SlackEvent(
                    event_id="lost",
                    team_id="T1",
                    payload={},
                    status="processing",
                    attempts=6,
                    processing_at=datetime.now(UTC) - timedelta(hours=1),
                ),
            ]
        )
        await db_session.commit()
        monkeypatch.setattr(
            slack, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(slack.process_slack_event, "delay", calls.append)
        await slack.recover_slack_events()
        assert calls == ["new"]
        lost = await db_session.get(SlackEvent, "lost", populate_existing=True)
        assert lost is not None and lost.status == "failed"
