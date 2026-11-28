"""Выбор модели CI-агента из профиля автора задачи."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest

from clients.cliproxy import CliproxyManagementClient
from services import test_agent
from tests.factories import make_llm_account
from tests.test_plan_mode import _non_closing_session_factory

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.users import User
    from tests.cliproxy_support import FakeCliproxy


class TestCiAgentModelRoute:
    async def test_route_uses_updated_profile_model(
        self,
        db_session: AsyncSession,
        current_user: User,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        @asynccontextmanager
        async def proxy() -> AsyncIterator[CliproxyManagementClient]:
            yield fake_cliproxy.client()

        monkeypatch.setattr(test_agent, "open_cliproxy_client", proxy)
        current_user.ci_agent_model = "custom-ci-model"
        account = await make_llm_account(
            db_session,
            owner_id=current_user.id,
            provider="openai",
            credential="ci-model.json",
        )
        fake_cliproxy.add_credential(
            "ci-model.json", provider="openai", models=["custom-ci-model", "second-ci-model"]
        )
        await db_session.commit()
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        route = await test_agent.ci_agent_route(current_user.id)
        assert route.account_id == account.id
        assert route.model == "custom-ci-model"
        current_user.ci_agent_model = "second-ci-model"
        await db_session.commit()
        route = await test_agent.ci_agent_route(current_user.id)
        assert route.model == "second-ci-model"

    @pytest.mark.parametrize("provider", ["xai", "google", "anthropic"])
    async def test_other_provider_effort_threshold_and_reservations(
        self,
        db_session: AsyncSession,
        current_user: User,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
        redis_client: Redis,
        provider: str,
    ) -> None:
        import uuid
        from datetime import UTC, datetime, timedelta
        from decimal import Decimal

        from db.models.enums import ReasoningEffort
        from services.ci_turn_gate import reservation_key

        @asynccontextmanager
        async def proxy() -> AsyncIterator[CliproxyManagementClient]:
            yield fake_cliproxy.client()

        monkeypatch.setattr(test_agent, "open_cliproxy_client", proxy)
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        current_user.ci_agent_provider = provider
        current_user.ci_agent_model = "grok-ci"
        current_user.ci_agent_effort = "high"
        accounts = []
        for i in range(2):
            account = await make_llm_account(
                db_session, owner_id=current_user.id, provider=provider, credential=f"grok-{i}"
            )
            fake_cliproxy.add_credential(f"grok-{i}", provider=provider, models=["grok-ci"])
            account.default_model = None
            account.usage_5h_pct = Decimal(92 if i == 0 else 10)
            account.usage_5h_resets_at = datetime.now(UTC) + timedelta(hours=3)
            account.turn_cost_pct = Decimal(2)
            accounts.append(account)
        await db_session.commit()
        await redis_client.set(
            reservation_key(current_user.id, uuid.uuid4()), str(accounts[0].id), ex=120
        )
        route = await test_agent.ci_agent_route(current_user.id)
        assert route.account_id == accounts[1].id
        assert route.effort is ReasoningEffort.HIGH
        assert route.provider_effort is ReasoningEffort.HIGH
        accounts[1].usage_5h_pct = Decimal(95)
        await db_session.commit()

        with pytest.raises(test_agent.CiLimitWaitError):
            await test_agent.ci_agent_route(current_user.id)
