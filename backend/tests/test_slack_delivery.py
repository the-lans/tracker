"""Отправка в Slack и поведение после неопределённого результата."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.slack import SlackIdentity, SlackSendUncertain
from db.models.chats import Chat, SlackConnection
from db.models.users import User
from services import slack_delivery
from services.errors import ConflictError


class FakeClient:
    def __init__(self, *, uncertain: bool = False) -> None:
        self.uncertain = uncertain
        self.calls = 0

    async def identity(self) -> SlackIdentity:
        return SlackIdentity(team_id="T1", user_id="U1")

    async def send(self, *, channel: str, text: str, thread_ts: str | None) -> dict[str, Any]:
        self.calls += 1
        assert channel == "C1" and thread_ts == "100.000001" and text == "Ответ"
        if self.uncertain:
            raise SlackSendUncertain()
        return {"channel": channel, "ts": "101.000001"}


def install_fake(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> None:
    monkeypatch.setenv("SLACK_USER_TOKEN", "test-token")

    @asynccontextmanager
    async def fake(_token: str):  # type: ignore[no-untyped-def]
        yield client

    monkeypatch.setattr(slack_delivery, "open_slack_client", fake)


async def make_chat(db: AsyncSession, user: User) -> Chat:
    chat = Chat(
        id=uuid.uuid4(),
        user_id=user.id,
        title="Тред",
        draft="Ответ",
        slack_team_id="T1",
        slack_channel_id="C1",
        slack_thread_ts="100.000001",
    )
    db.add_all([chat, SlackConnection(user_id=user.id, team_id="T1", slack_user_id="U1")])
    await db.commit()
    return chat


async def test_success_sends_once_and_clears_draft(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient()
    install_fake(monkeypatch, client)
    chat = await make_chat(db_session, current_user)
    result = await slack_delivery.send_slack_draft(db_session, user=current_user, chat_id=chat.id)
    assert result.slack_ts == "101.000001" and client.calls == 1
    await db_session.refresh(chat)
    assert chat.draft == "" and chat.delivery_status is None


async def test_ambiguous_send_blocks_retries_and_preserves_draft(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(uncertain=True)
    install_fake(monkeypatch, client)
    chat = await make_chat(db_session, current_user)
    with pytest.raises(ConflictError, match="неизвестен"):
        await slack_delivery.send_slack_draft(db_session, user=current_user, chat_id=chat.id)
    with pytest.raises(ConflictError, match="неизвестен"):
        await slack_delivery.send_slack_draft(db_session, user=current_user, chat_id=chat.id)
    assert client.calls == 1
    await db_session.refresh(chat)
    assert chat.delivery_status == "unknown" and chat.draft == "Ответ"
    await slack_delivery.resolve_delivery(
        db_session, user=current_user, chat_id=chat.id, was_sent=False
    )
    assert chat.draft == "Ответ" and chat.delivery_status is None


async def test_delivery_timeout_stays_uncertain_until_user_checks(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SlowClient(FakeClient):
        async def send(self, *, channel: str, text: str, thread_ts: str | None) -> dict[str, Any]:
            self.calls += 1
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    client = SlowClient()
    install_fake(monkeypatch, client)
    monkeypatch.setattr(slack_delivery, "_DELIVERY_TIMEOUT_SECONDS", 0.01)
    chat = await make_chat(db_session, current_user)
    with pytest.raises(ConflictError, match="неизвестен"):
        await slack_delivery.send_slack_draft(db_session, user=current_user, chat_id=chat.id)
    with pytest.raises(ConflictError, match="неизвестен"):
        await slack_delivery.send_slack_draft(db_session, user=current_user, chat_id=chat.id)
    await db_session.refresh(chat)
    assert client.calls == 1 and chat.delivery_status == "unknown" and chat.draft == "Ответ"


async def test_named_mention_draft_survives_reload_and_sends_slack_id(
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MentionClient(FakeClient):
        async def send(self, *, channel: str, text: str, thread_ts: str | None) -> dict[str, Any]:
            self.calls += 1
            assert text == "Привет <@U2>, проверь релиз"
            assert channel == "C1" and thread_ts == "100.000001"
            return {"channel": channel, "ts": "101.000001"}

    client = MentionClient()
    install_fake(monkeypatch, client)
    chat = await make_chat(db_session, current_user)
    draft = "Привет <@U2>, проверь релиз"
    saved = await authed_client.put(f"/chats/{chat.id}/draft", json={"draft": draft})
    assert saved.status_code == 200 and saved.json()["draft"] == draft
    assert (await authed_client.get(f"/chats/{chat.id}")).json()["draft"] == draft
    sent = await authed_client.post(f"/chats/{chat.id}/send")
    assert sent.status_code == 200 and sent.json()["content"] == draft
    assert client.calls == 1
