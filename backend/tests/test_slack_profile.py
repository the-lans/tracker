"""Личные секреты Slack и изоляция подключений одного workspace."""

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.slack import router as slack_router
from clients.slack import SlackClient, SlackError, SlackIdentity
from db.models.chats import SlackConnection, SlackEvent
from db.models.users import User
from services import slack_delivery
from services.crypto import decrypt, encrypt
from services.slack_errors import EXPECTED_SCOPES
from tasks import slack
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_slack_delivery import FakeClient, make_chat
from tests.test_slack_events import signed


@pytest.fixture
def slack_identity(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> list[str]:
    seen: list[str] = []

    class Client(SlackClient):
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
            assert method == "users.info" and data == {"user": "U1"}
            return {
                "user": {
                    "id": "U1",
                    "profile": {
                        "display_name": "Мой ник",
                        "image_72": "https://avatars.slack-edge.com/me.png",
                    },
                }
            }

        async def identity(self) -> SlackIdentity:
            return SlackIdentity(team_id="T1", user_id="U1", scopes=getattr(request, "param", None))

    @asynccontextmanager
    async def open_client(token: str) -> AsyncIterator[Client]:
        seen.append(token)
        yield Client()

    monkeypatch.setattr("api.slack.open_slack_client", open_client)
    monkeypatch.setattr(slack.sync_slack_connection, "delay", lambda _: None)
    return seen


async def test_profile_secrets_are_private_and_reused(
    authed_client: AsyncClient,
    db_session: AsyncSession,
    current_user: User,
    slack_identity: list[str],
) -> None:
    body = {"slack_user_id": "U1", "token": "personal-token", "signing_secret": "personal-secret"}
    response = await authed_client.put("/profile/slack", json=body)
    assert response.status_code == 200 and response.json()["personal_credentials"]
    assert response.json()["display_name"] == "Мой ник"
    assert response.json()["avatar_url"] == "https://avatars.slack-edge.com/me.png"
    assert "personal-token" not in response.text and "personal-secret" not in response.text
    connection = await db_session.get(SlackConnection, current_user.id)
    assert connection is not None
    assert connection.token_encrypted != body["token"]
    assert decrypt(connection.token_encrypted or "") == body["token"]
    response = await authed_client.put("/profile/slack", json={"slack_user_id": "U1"})
    assert response.status_code == 200 and slack_identity == ["personal-token"] * 4
    assert "encrypted" not in (await authed_client.get("/profile/slack")).text
    assert (await authed_client.delete("/profile/slack")).json()["connected"] is False


async def test_wrong_identity_does_not_save(
    authed_client: AsyncClient,
    db_session: AsyncSession,
    current_user: User,
    slack_identity: list[str],
) -> None:
    response = await authed_client.put(
        "/profile/slack",
        json={
            "slack_user_id": "U2",
            "token": "token",
            "signing_secret": "secret",
        },
    )
    assert response.status_code == 422
    assert await db_session.get(SlackConnection, current_user.id) is None


async def test_same_workspace_has_personal_queues(
    authed_client: AsyncClient,
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = User(email="slack-other@example.com", role="user")
    db_session.add(other)
    await db_session.flush()
    for user in (current_user, other):
        db_session.add(
            SlackConnection(
                user_id=user.id,
                team_id="T1",
                slack_user_id="U1",
                token_encrypted=encrypt(f"token-{user.id}"),
                signing_secret_encrypted=encrypt("secret"),
            )
        )
    await db_session.commit()
    calls: list[str] = []
    monkeypatch.setattr(slack.process_slack_event, "delay", calls.append)
    payload = json.dumps(
        {"type": "event_callback", "team_id": "T1", "event_id": "Ev1", "event": {"type": "message"}}
    ).encode()
    for _ in range(2):
        assert (
            await authed_client.post("/slack/events", content=payload, headers=signed(payload))
        ).status_code == 200
    assert set(calls) == {f"{user.id.hex}:Ev1" for user in (current_user, other)}
    assert (await authed_client.delete("/profile/slack")).status_code == 200
    assert await db_session.get(SlackConnection, other.id) is not None
    assert await db_session.get(SlackEvent, f"{other.id.hex}:Ev1") is not None
    assert await db_session.get(SlackEvent, f"{current_user.id.hex}:Ev1") is None


@pytest.mark.parametrize("channel", ["D1", "C1"])
@pytest.mark.parametrize("has_access", [False, True])
async def test_shared_secret_respects_personal_channel_access(
    channel: str,
    has_access: bool,
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add(
        SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            token_encrypted=encrypt("own-token"),
            signing_secret_encrypted=encrypt("shared-secret"),
        )
    )
    db_session.add(
        SlackEvent(
            event_id="personal-event",
            team_id="T1",
            user_id=current_user.id,
            payload={"event": {"type": "message", "channel": channel}},
        )
    )
    await db_session.commit()
    called: list[bool] = []

    class Client(SlackClient):
        def __init__(self) -> None:
            pass

        async def identity(self) -> SlackIdentity:
            return SlackIdentity(team_id="T1", user_id="U1")

        async def direct_conversations(self) -> list[dict[str, str]]:
            return [{"id": "D1"}] if has_access else [{"id": "D2"}]

        async def call(
            self,
            method: str,
            data: Mapping[str, Any],
            *,
            sending: bool = False,
            form_post: bool = False,
        ) -> dict[str, Any]:
            if method == "users.info":
                return {"user": {"id": data["user"], "profile": {}}}
            assert method == "conversations.history" and data["channel"] == "C1"
            if not has_access:
                raise SlackError("not_in_channel")
            return {"messages": []}

    @asynccontextmanager
    async def open_client(token: str) -> AsyncIterator[Client]:
        assert token == "own-token"
        yield Client()

    async def process(*args: Any, **kwargs: Any) -> None:
        called.append(True)

    monkeypatch.setattr(slack, "async_session_factory", _non_closing_session_factory(db_session))
    monkeypatch.setattr(slack, "open_slack_client", open_client)
    monkeypatch.setattr(slack, "process_event", process)
    await slack._process("personal-event")
    assert called == ([True] if has_access else [])
    event = await db_session.get(SlackEvent, "personal-event", populate_existing=True)
    assert event is not None and event.status == "done"


async def test_profile_does_not_expose_other_users_connection(
    authed_client: AsyncClient,
    db_session: AsyncSession,
    admin_user: User,
) -> None:
    db_session.add(
        SlackConnection(
            user_id=admin_user.id,
            team_id="T1",
            slack_user_id="U2",
            token_encrypted=encrypt("other-token"),
            signing_secret_encrypted=encrypt("other-secret"),
        )
    )
    await db_session.commit()
    response = await authed_client.get("/profile/slack")
    assert response.status_code == 200 and not response.json()["connected"]
    assert response.json()["slack_user_id"] is None
    await authed_client.delete("/profile/slack")
    assert await db_session.get(SlackConnection, admin_user.id) is not None


async def test_saved_secret_verifies_challenge_without_server_configuration(
    api_client: AsyncClient,
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
    db_session.add(
        SlackConnection(
            user_id=current_user.id,
            team_id="T1",
            slack_user_id="U1",
            token_encrypted=encrypt("token"),
            signing_secret_encrypted=encrypt("own-secret"),
        )
    )
    await db_session.commit()
    payload = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    response = await api_client.post(
        "/slack/events", content=payload, headers=signed(payload, "own-secret")
    )
    assert response.status_code == 200 and response.json() == {"challenge": "abc"}
    response = await api_client.post(
        "/slack/events", content=payload, headers=signed(payload, "wrong")
    )
    assert response.status_code == 401


async def test_delivery_uses_personal_token_instead_of_server_token(
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = await make_chat(db_session, current_user)
    connection = await db_session.get(SlackConnection, current_user.id)
    assert connection is not None
    connection.token_encrypted = encrypt("personal-token")
    await db_session.commit()
    monkeypatch.setenv("SLACK_USER_TOKEN", "wrong-server-token")

    @asynccontextmanager
    async def open_client(token: str) -> AsyncIterator[FakeClient]:
        assert token == "personal-token"
        yield FakeClient()

    monkeypatch.setattr(slack_delivery, "open_slack_client", open_client)
    message = await slack_delivery.send_slack_draft(db_session, user=current_user, chat_id=chat.id)
    assert message.content == "Ответ"


class TestConnectionRecovery:
    async def test_retry_ownership(
        self, *, authed_client: AsyncClient, db_session: AsyncSession, current_user: User
    ) -> None:
        other = User(email="retry-other@example.com", role="user")
        db_session.add(other)
        await db_session.flush()
        db_session.add(SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1"))
        for key, owner, status in [
            ("own", current_user.id, "failed"),
            ("other", other.id, "failed"),
            ("active", current_user.id, "processing"),
            ("done", current_user.id, "done"),
        ]:
            db_session.add(
                SlackEvent(
                    event_id=key, team_id="T1", user_id=owner, payload={}, status=status, attempts=6
                )
            )
        await db_session.commit()
        response = await authed_client.get("/profile/slack")
        assert response.json()["failed_events"] == 1
        for _ in range(2):
            response = await authed_client.post("/profile/slack/retry")
            assert response.status_code == 200 and response.json()["failed_events"] == 0
        for key, status in [
            ("own", "queued"),
            ("other", "failed"),
            ("active", "processing"),
            ("done", "done"),
        ]:
            event = await db_session.get(SlackEvent, key, populate_existing=True)
            assert event is not None and event.status == status
            assert event.attempts == (0 if key == "own" else 6)

    @pytest.mark.parametrize("slack_identity", [None, (), ("users:read",)], indirect=True)
    async def test_saved_scopes(
        self, *, authed_client: AsyncClient, slack_identity: list[str]
    ) -> None:
        response = await authed_client.put(
            "/profile/slack",
            json={"slack_user_id": "U1", "token": "token", "signing_secret": "secret"},
        )
        assert response.status_code == 200
        saved = response.json()
        profile = (await authed_client.get("/profile/slack")).json()
        assert profile["scopes_checked"] == saved["scopes_checked"]
        assert profile["missing_scopes"] == saved["missing_scopes"]
        if saved["scopes_checked"]:
            assert set(saved["missing_scopes"]) in (
                EXPECTED_SCOPES,
                EXPECTED_SCOPES - {"users:read"},
            )
        else:
            assert saved["missing_scopes"] == []

    def test_openapi_contract(self) -> None:
        app = FastAPI()
        app.include_router(slack_router)
        spec = app.openapi()
        response = spec["components"]["schemas"]["SlackConnectionResponse"]["properties"]
        assert {
            "sync_warning",
            "scopes_checked",
            "missing_scopes",
            "failed_events",
        } <= response.keys()
        retry = spec["paths"]["/profile/slack/retry"]["post"]
        assert "requestBody" not in retry
        assert retry["responses"]["200"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/SlackConnectionResponse",
        }
