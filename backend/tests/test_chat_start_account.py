"""Стартовый аккаунт чатов: личная настройка и общий маршрутизатор лимитов."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import LlmAccountStatus
from db.models.llm import LlmAccount
from db.models.users import User
from services import chat_llm
from services.ci_turn_gate import reservation_key
from services.llm_account_choice import LlmLimitWaitError
from tests.factories import make_llm_account


async def test_profile_chat_start_account_is_personal_and_optional(
    db_session: AsyncSession,
    current_user: User,
    admin_user: User,
    authed_client: AsyncClient,
) -> None:
    own = await make_llm_account(db_session, owner_id=current_user.id)
    other = await make_llm_account(db_session, owner_id=admin_user.id)
    disabled = await make_llm_account(
        db_session, owner_id=current_user.id, status=LlmAccountStatus.DISABLED
    )
    await db_session.commit()
    assert (await authed_client.get("/profile")).json()["chat_start_llm_account_id"] is None
    saved = await authed_client.put("/profile/chat-start-account", json={"account_id": str(own.id)})
    assert saved.status_code == 200 and saved.json()["chat_start_llm_account_id"] == str(own.id)
    assert (await authed_client.get("/profile")).json()["chat_start_llm_account_id"] == str(own.id)
    assert (
        await authed_client.put("/profile/chat-start-account", json={"account_id": str(other.id)})
    ).status_code == 404
    assert (
        await authed_client.put(
            "/profile/chat-start-account", json={"account_id": str(disabled.id)}
        )
    ).status_code == 422
    reset = await authed_client.put("/profile/chat-start-account", json={"account_id": None})
    assert reset.status_code == 200 and reset.json()["chat_start_llm_account_id"] is None


async def test_deleted_start_account_returns_to_automatic(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    account = await make_llm_account(db_session, owner_id=current_user.id)
    current_user.chat_start_llm_account_id = account.id
    await db_session.commit()
    await db_session.execute(sa.delete(LlmAccount).where(LlmAccount.id == account.id))
    await db_session.commit()
    await db_session.refresh(current_user)
    assert current_user.chat_start_llm_account_id is None


async def test_chat_route_reuses_start_threshold_switch_and_wait_policy(
    db_session: AsyncSession,
    current_user: User,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await make_llm_account(db_session, owner_id=current_user.id, credential="first")
    second = await make_llm_account(db_session, owner_id=current_user.id, credential="second")
    now = datetime.now(UTC)
    for account in (first, second):
        account.usage_5h_pct = Decimal(5)
        account.usage_5h_resets_at = now + timedelta(hours=4)
        account.usage_week_pct = Decimal(10)
        account.usage_week_resets_at = now + timedelta(days=5)
        account.window_started_at = now - timedelta(hours=1)
    current_user.chat_start_llm_account_id = second.id
    await db_session.commit()

    class Proxy:
        async def list_credentials(self) -> list[Any]:
            return [
                SimpleNamespace(name=name, disabled=False, requires_sign_in=False, auth_index=name)
                for name in ("first", "second")
            ]

    @asynccontextmanager
    async def proxy():  # type: ignore[no-untyped-def]
        yield Proxy()

    async def refresh(**kwargs: Any) -> None:
        pass

    async def weekly(*args: Any) -> int:
        return 98

    monkeypatch.setattr(chat_llm, "open_cliproxy_client", proxy)
    monkeypatch.setattr(chat_llm, "refresh_account_usage", refresh)
    monkeypatch.setattr(chat_llm, "get_llm_week_threshold", weekly)

    async def choose(previous: uuid.UUID | None) -> uuid.UUID:
        generation = uuid.uuid4()
        try:
            route = await chat_llm.choose_chat_route(
                db_session,
                redis_client,
                user=current_user,
                generation_id=generation,
                previous_id=previous,
            )
            return route.account_id
        finally:
            await redis_client.delete(reservation_key(current_user.id, generation))

    assert await choose(None) == second.id
    assert (
        await choose(first.id) == first.id
    )  # A preference change does not restart an existing session.
    second.status = LlmAccountStatus.DISABLED
    second.disabled_reason = "Модель недоступна"
    await db_session.commit()
    assert await choose(second.id) == first.id
    assert await choose(None) == first.id
    second.status = LlmAccountStatus.ACTIVE
    second.disabled_reason = None
    second.usage_5h_pct = Decimal(current_user.llm_switch_threshold_5h_pct)
    await db_session.commit()
    assert await choose(second.id) == first.id
    assert await choose(None) == first.id  # Unavailable preferred account is not a hard pin.
    first.usage_5h_pct = Decimal(current_user.llm_switch_threshold_5h_pct)
    await db_session.commit()
    with pytest.raises(LlmLimitWaitError):
        await choose(second.id)
    first.usage_5h_pct = Decimal(5)
    current_user.chat_start_llm_account_id = None
    await db_session.commit()
    assert await choose(None) == first.id
