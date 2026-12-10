"""Выбор модели CI-агента из профиля автора задачи."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from clients.cliproxy import CliproxyManagementClient
from services import test_agent
from services.llm_usage import refresh_account_usage as original_usage
from tests.factories import make_llm_account
from tests.test_plan_mode import _non_closing_session_factory

if TYPE_CHECKING:
    from pathlib import Path

    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.users import User
    from tests.cliproxy_support import FakeCliproxy


class TestCiAgentModelRoute:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "services.test_admission.acquire",
            AsyncMock(
                return_value=(
                    {"slot": 0, "memory": 768 * 1024 * 1024, "stage": "run"},
                    None,
                )
            ),
        )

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
        from db.models.llm import LlmAccount
        from services.account_router import ROUTE_LOCK_KEY
        from services.ci_settings import ci_account_models as original_models

        async def models(proxy: CliproxyManagementClient, account: LlmAccount) -> list[str]:
            assert not await redis_client.exists(ROUTE_LOCK_KEY.format(user_id=current_user.id))
            result = await original_models(proxy, account)
            # Параллельная сессия зарезервировала аккаунт во время опроса моделей.
            await redis_client.set(
                reservation_key(current_user.id, reservation),
                str(accounts[0].id),
                ex=120,
            )
            return result

        async def usage(
            *, cliproxy: CliproxyManagementClient, account: LlmAccount, **kwargs: Any
        ) -> Any:
            assert not await redis_client.exists(ROUTE_LOCK_KEY.format(user_id=current_user.id))
            return await original_usage(cliproxy=cliproxy, account=account, **kwargs)

        reservation = uuid.uuid4()
        monkeypatch.setattr(test_agent, "ci_account_models", models)
        monkeypatch.setattr(test_agent, "refresh_account_usage", usage)
        route = await test_agent.ci_agent_route(current_user.id)
        assert route.account_id == accounts[1].id
        assert route.effort is ReasoningEffort.HIGH
        assert route.provider_effort is ReasoningEffort.HIGH
        accounts[1].usage_5h_pct = Decimal(95)
        await db_session.commit()

        with pytest.raises(test_agent.CiLimitWaitError):
            await test_agent.ci_agent_route(current_user.id)

    @pytest.mark.parametrize("expired", [False, True])
    @pytest.mark.parametrize("error_kind", ["event", "assistant", "http"])
    async def test_limit_from_session_excludes_account_for_next_session(
        self,
        db_session: AsyncSession,
        current_user: User,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
        redis_client: Redis,
        tmp_path: Path,
        error_kind: str,
        expired: bool,
    ) -> None:
        import json
        import uuid
        from dataclasses import replace
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        from db.models.enums import LlmAccountStatus
        from db.models.repositories import Repository
        from db.models.test_runs import TestRun
        from services import test_runs
        from services.llm_routing import read_route
        from tests.factories import make_task
        from tests.fakes import make_assistant_error, make_rate_limit_event, make_result_message

        current_user.ci_agent_provider = "xai"
        current_user.ci_agent_model = "test-model"
        current_user.ci_agent_effort = "low"
        accounts = []
        for i in range(2):
            account = await make_llm_account(
                db_session,
                owner_id=current_user.id,
                provider="xai",
                credential=f"limit-{i}",
            )
            fake_cliproxy.add_credential(f"limit-{i}", provider="xai", models=["test-model"])
            accounts.append(account)
        if expired:
            accounts[0].status = LlmAccountStatus.RATE_LIMITED
            accounts[0].rate_limit_resets_at = datetime.now(UTC) - timedelta(seconds=1)
        task = await make_task(db_session, created_by=current_user.id)
        repository = Repository(name="limit-repo", git_url="https://example.com/limit.git")
        db_session.add(repository)
        await db_session.flush()
        run = TestRun(
            task_id=task.id,
            repository_id=repository.id,
            idempotency_key=uuid.uuid4(),
            check="unit",
            source="ci-agent",
            profile={"timeout_seconds": 10},
            repository_name=repository.name,
        )
        db_session.add(run)
        await db_session.commit()
        disconnected = False

        @asynccontextmanager
        async def proxy() -> AsyncIterator[CliproxyManagementClient]:
            yield fake_cliproxy.client()

        async def cli_env(**kwargs: Any) -> dict[str, str]:
            return {"TRACKER_SESSION_DOCKER_SPEC": json.dumps({"docker_args": []})}

        async def cancelled(*args: Any) -> bool:
            return False

        async def cleanup(run_id: uuid.UUID) -> None:
            assert disconnected
            await test_runs.update_run(run_id, cleanup_status="done")

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if set(values) != {"heartbeat_at"}:
                await test_runs.update_run(run_id, **values)

        class Client:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def connect(self) -> None:
                pass

            async def query(self, *args: Any) -> None:
                pass

            async def receive_response(self) -> AsyncIterator[Any]:
                result = make_result_message(is_error=True)
                if error_kind == "event":
                    yield make_rate_limit_event(
                        "rejected",
                        resets_at=int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
                    )
                    pinned = await read_route(redis_client, run.id)
                    assert pinned is not None and pinned.account_id == accounts[0].id
                elif error_kind == "assistant":
                    yield make_assistant_error("rate_limit")
                else:
                    result = replace(result, api_error_status=429)
                yield result

            async def disconnect(self) -> None:
                nonlocal disconnected
                disconnected = True

            async def interrupt(self) -> None:
                pass

        for module in (test_agent, test_runs):
            monkeypatch.setattr(
                module, "async_session_factory", _non_closing_session_factory(db_session)
            )
        monkeypatch.setattr(test_agent, "open_cliproxy_client", proxy)
        monkeypatch.setattr(test_agent, "session_config_dir", lambda _: tmp_path)
        monkeypatch.setattr(test_agent, "build_session_cli_env", cli_env)
        monkeypatch.setattr(
            test_agent, "build_claude_agent_options", lambda **kw: SimpleNamespace()
        )
        monkeypatch.setattr(test_agent, "TrackerSdkClient", Client)
        monkeypatch.setattr(test_agent, "cancelled", cancelled)
        monkeypatch.setattr(test_agent, "cleanup_run", cleanup)
        monkeypatch.setattr(test_agent, "update_run", update)
        await test_agent.execute_ci_agent(run.id)
        await db_session.refresh(run)
        await db_session.refresh(accounts[0])
        assert run.status == "ci_error"
        assert run.cleanup_status == "done"
        assert accounts[0].status is LlmAccountStatus.RATE_LIMITED
        next_route = await test_agent.ci_agent_route(current_user.id)
        assert next_route.account_id == accounts[1].id
