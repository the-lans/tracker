"""Восстановление очереди не должно отдавать новую попытку старому воркеру."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackIdentity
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
    async def open_client(_token: str):  # type: ignore[no-untyped-def]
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
