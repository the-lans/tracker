"""
Сроки реальных отказов, конкурирующие опросы и уведомления всех потребителей.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from clients.cliproxy import ApiCallResult, CliproxyManagementClient, OAuthState, OAuthStatus
from db.models.enums import LlmAccountStatus
from services import llm_account_checks, test_agent
from services.errors import ValidationError
from services.llm_account_checks import poll_account_usage
from services.llm_account_login import _bind, _Record
from services.llm_accounts import mark_account_rate_limited
from services.llm_usage import managed_limit_write, refresh_account_usage
from services.notifications import NotificationEvent
from tests.factories import make_llm_account, make_user
from tests.test_plan_mode import _non_closing_session_factory

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.llm import LlmAccount
    from tests.cliproxy_support import FakeCliproxy

_NOW = datetime(2026, 11, 30, 9, tzinfo=UTC)
_USAGE = "https://chatgpt.com/backend-api/wham/usage"


def _status(account: LlmAccount) -> LlmAccountStatus:
    return account.status


def _usage(pct: int = 20) -> str:
    return json.dumps(
        {
            "plan_type": "pro",
            "rate_limit": {
                "allowed": pct < 100,
                "primary_window": {
                    "used_percent": pct,
                    "limit_window_seconds": 604800,
                    "reset_at": int((_NOW + timedelta(days=3)).timestamp()),
                },
                "secondary_window": None,
            },
        }
    )


class TestUsageConcurrency:
    @pytest.mark.parametrize(
        ("status", "newer_attempt"),
        [
            (LlmAccountStatus.DISABLED, True),
            (LlmAccountStatus.LOGIN_REQUIRED, True),
            (LlmAccountStatus.DISABLED, False),
        ],
    )
    async def test_delayed_status(
        self,
        *,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
        status: LlmAccountStatus,
        newer_attempt: bool,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session,
            owner_id=owner.id,
            provider="openai",
            credential="race.json",
            status=LlmAccountStatus.RATE_LIMITED,
        )
        fake_cliproxy.add_credential("race.json", provider="codex")
        proxy = fake_cliproxy.client()

        async def completed_after_status_changed(**kwargs: Any) -> ApiCallResult:
            await db_session.execute(
                sa.text(
                    "UPDATE llm_accounts SET status=CAST(:status AS llm_account_status), "
                    "usage_attempted_at=:at WHERE id=:id"
                ),
                {
                    "status": status.value,
                    "at": _NOW + timedelta(seconds=1) if newer_attempt else None,
                    "id": account.id,
                },
            )
            await db_session.commit()
            return ApiCallResult(200, _usage())

        monkeypatch.setattr(proxy, "api_call", completed_after_status_changed)
        await poll_account_usage(db_session, proxy, account, now=_NOW)
        await db_session.refresh(account)
        assert _status(account) is status
        assert account.usage_checked_at == (None if newer_attempt else _NOW)

    async def test_changed_credential(
        self,
        *,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session, owner_id=owner.id, provider="openai", credential="old.json"
        )
        proxy = fake_cliproxy.client()

        async def replaced_during_network(**kwargs: Any) -> ApiCallResult:
            await db_session.execute(
                sa.text("UPDATE llm_accounts SET cliproxy_credential='new.json' WHERE id=:id"),
                {"id": account.id},
            )
            await db_session.commit()
            return ApiCallResult(200, _usage(100))

        monkeypatch.setattr(proxy, "api_call", replaced_during_network)
        result = await refresh_account_usage(
            cliproxy=proxy, account=account, db_session=db_session, auth_index="old", now=_NOW
        )
        assert result is None
        assert account.cliproxy_credential == "new.json"
        assert _status(account) is LlmAccountStatus.ACTIVE
        assert account.usage_checked_at is None

    async def test_completed_login(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session, owner_id=owner.id, provider="openai", credential="same-name.json"
        )
        fake_cliproxy.add_credential("same-name.json", provider="codex")
        proxy = fake_cliproxy.client()
        sent: list[Any] = []
        first = True

        async def no_log(**kwargs: Any) -> None:
            return None

        async def notify(*args: Any, **kwargs: Any) -> None:
            sent.append(kwargs)

        async def old_token_response(**kwargs: Any) -> ApiCallResult:
            nonlocal first
            if first:
                first = False
                await _bind(
                    db_session,
                    proxy,
                    account,
                    record=_Record(
                        state="new-login", deadline="2030-01-01T00:00:00+00:00", known=None
                    ),
                    status=OAuthStatus(
                        state=OAuthState.OK, credential="same-name.json", error=None
                    ),
                )
            return ApiCallResult(401, "{}")

        monkeypatch.setattr(proxy, "api_call", old_token_response)
        monkeypatch.setattr(llm_account_checks, "notify_user_event", notify)
        monkeypatch.setattr("services.llm_usage.write_app_log", no_log)
        await refresh_account_usage(
            cliproxy=proxy, account=account, db_session=db_session, auth_index="old", now=_NOW
        )
        await db_session.refresh(account)
        assert _status(account) is LlmAccountStatus.ACTIVE
        assert account.usage_attempted_at is not None and account.usage_attempted_at > _NOW
        assert not sent


class TestProviderCooldown:
    async def test_general_quota(
        self,
        *,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session, owner_id=owner.id, provider="openai", credential="quota.json"
        )
        fake_cliproxy.add_credential("quota.json", provider="codex")
        until = _NOW + timedelta(hours=1)
        await mark_account_rate_limited(db_session, account.id, resets_at=until, now=_NOW)
        fake_cliproxy.api_responses[_USAGE] = 200, _usage()
        await poll_account_usage(db_session, fake_cliproxy.client(), account, now=_NOW)
        assert _status(account) is LlmAccountStatus.RATE_LIMITED
        assert account.rate_limit_resets_at == until
        assert account.provider_rate_limit_resets_at == until
        await poll_account_usage(db_session, fake_cliproxy.client(), account, now=until)
        assert _status(account) is LlmAccountStatus.ACTIVE
        assert account.provider_rate_limit_resets_at is None

    async def test_quota_reset(
        self,
        *,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session, owner_id=owner.id, provider="openai", credential="both.json"
        )
        fake_cliproxy.add_credential("both.json", provider="codex")
        fake_cliproxy.api_responses[_USAGE] = 200, _usage(100)
        await poll_account_usage(db_session, fake_cliproxy.client(), account, now=_NOW)
        assert account.provider_rate_limit_resets_at is None
        until = _NOW + timedelta(minutes=5)
        await mark_account_rate_limited(db_session, account.id, resets_at=until, now=_NOW)
        fake_cliproxy.api_responses[_USAGE] = 200, _usage(0)
        await poll_account_usage(db_session, fake_cliproxy.client(), account, now=_NOW)
        assert _status(account) is LlmAccountStatus.RATE_LIMITED
        assert account.rate_limit_resets_at == until


class TestUsageNotifications:
    async def test_once_per_consumer(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = await make_user(db_session)
        owner.ci_agent_provider = "openai"
        owner.ci_agent_model = "gpt-6.1-sol"
        account = await make_llm_account(
            db_session,
            owner_id=owner.id,
            provider="openai",
            credential="auth.json",
            default_model="gpt-6.1-sol",
        )
        fake_cliproxy.add_credential("auth.json", provider="codex", models=["gpt-6.1-sol"])
        fake_cliproxy.api_responses[_USAGE] = 401, "{}"
        sent: list[Any] = []

        async def notify(*args: Any, **kwargs: Any) -> None:
            sent.append(kwargs["event"])

        async def no_log(**kwargs: Any) -> None:
            return None

        @asynccontextmanager
        async def proxy() -> AsyncIterator[CliproxyManagementClient]:
            yield fake_cliproxy.client()

        monkeypatch.setattr(llm_account_checks, "notify_user_event", notify)
        monkeypatch.setattr("services.llm_usage.write_app_log", no_log)
        monkeypatch.setattr(test_agent, "open_cliproxy_client", proxy)
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        with pytest.raises(ValidationError):
            await test_agent.ci_agent_route(owner.id)
        await db_session.refresh(account)
        assert _status(account) is LlmAccountStatus.LOGIN_REQUIRED
        await llm_account_checks.check_llm_accounts(
            db_session, redis_client=redis_client, cliproxy=fake_cliproxy.client(), now=_NOW
        )
        assert sent == [NotificationEvent.LLM_LOGIN_REQUIRED]


class TestRepeatedRateLimit:
    @pytest.mark.parametrize(
        ("first_minutes", "second_minutes", "delay_seconds", "expected_seconds"),
        [
            (5, None, 1, 300),
            (None, None, 10, 3600),
            (5, 10, 1, 600),
            (5, None, 301, 3901),
        ],
    )
    async def test_reset_deadline(
        self,
        *,
        db_session: AsyncSession,
        first_minutes: int | None,
        second_minutes: int | None,
        delay_seconds: int,
        expected_seconds: int,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(db_session, owner_id=owner.id)
        first = _NOW + timedelta(minutes=first_minutes) if first_minutes is not None else None
        second = _NOW + timedelta(minutes=second_minutes) if second_minutes is not None else None
        await mark_account_rate_limited(db_session, account.id, resets_at=first, now=_NOW)
        await mark_account_rate_limited(
            db_session, account.id, resets_at=second, now=_NOW + timedelta(seconds=delay_seconds)
        )
        await db_session.refresh(account)
        expected = _NOW + timedelta(seconds=expected_seconds)
        assert account.provider_rate_limit_resets_at == expected
        assert account.rate_limit_resets_at == expected


class TestLegacyCooldown:
    @pytest.mark.parametrize("prior_quota", [20, 100])
    async def test_rollback_writer(
        self,
        *,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
        prior_quota: int,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session, owner_id=owner.id, provider="openai", credential="rollback.json"
        )
        fake_cliproxy.add_credential("rollback.json", provider="codex")
        fake_cliproxy.api_responses[_USAGE] = 200, _usage(prior_quota)
        await poll_account_usage(db_session, fake_cliproxy.client(), account, now=_NOW)
        assert account.provider_rate_limit_resets_at is None
        until = account.rate_limit_resets_at or _NOW + timedelta(hours=1)
        # Старый OAuth возвращает active, а старый обработчик отказа пишет только два поля.
        await db_session.execute(
            sa.text("UPDATE llm_accounts SET status='active' WHERE id=:id"), {"id": account.id}
        )
        await db_session.execute(
            sa.text(
                "UPDATE llm_accounts SET status='rate_limited', "
                "rate_limit_resets_at=:until WHERE id=:id"
            ),
            {"until": until, "id": account.id},
        )
        await db_session.commit()
        await db_session.refresh(account)
        assert account.provider_rate_limit_resets_at == until
        fake_cliproxy.api_responses[_USAGE] = 200, _usage(0)
        await poll_account_usage(db_session, fake_cliproxy.client(), account, now=_NOW)
        assert _status(account) is LlmAccountStatus.RATE_LIMITED
        assert account.rate_limit_resets_at == until
        assert account.provider_rate_limit_resets_at == until

    async def test_failed_managed_write(self, *, db_session: AsyncSession) -> None:
        with pytest.raises(DBAPIError):
            async with managed_limit_write(db_session):
                await db_session.execute(sa.text("SELECT 1 / 0"))
        assert await db_session.scalar(sa.text("SELECT 1")) == 1
        flag = await db_session.scalar(
            sa.text("SELECT current_setting('tracker.managed_llm_limits', true)")
        )
        assert flag != "on"
