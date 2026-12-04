"""
Периодическая сверка LLM-аккаунтов с прокси (разделы 16.2, 19.5, 19.7 ТЗ).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy as sa

from clients.cliproxy import CliproxyManagementClient
from db.models.enums import LlmAccountStatus
from db.models.llm import LlmAccount
from services.account_router import TaskAccountRouter
from services.errors import ExternalServiceError
from services.llm_account_checks import (
    AccountsCheckResult,
    _check_account,
    _sync_automatic_disable,
    check_llm_accounts,
    require_login,
)
from services.llm_account_login import start_login
from services.llm_accounts import set_account_enabled
from services.notifications import NotificationEvent
from tests.cliproxy_support import FakeCliproxy
from tests.factories import make_llm_account, make_task, make_user

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

_NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
_ANTHROPIC_USAGE = "https://api.anthropic.com/api/oauth/usage"
_OPENAI_USAGE = "https://chatgpt.com/backend-api/wham/usage"
_NEW_CREDENTIAL = "new-owner@example.com.json"


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[NotificationEvent, uuid.UUID]]:
    sent: list[tuple[NotificationEvent, uuid.UUID]] = []

    async def record(
        _db: AsyncSession,
        *,
        event: NotificationEvent,
        user_id: uuid.UUID,
        **_: Any,
    ) -> None:
        sent.append((event, user_id))

    async def no_app_log(**_: Any) -> None:
        return None

    monkeypatch.setattr("services.llm_account_checks.notify_user_event", record)
    monkeypatch.setattr("services.llm_usage.write_app_log", no_app_log)
    return sent


async def _account(
    db_session: AsyncSession,
    fake_cliproxy: FakeCliproxy,
    *,
    provider: str = "anthropic",
    status: LlmAccountStatus = LlmAccountStatus.ACTIVE,
    in_proxy: bool = True,
) -> LlmAccount:
    owner = await make_user(db_session)
    credential = f"{uuid.uuid4().hex}@example.com.json"
    account = await make_llm_account(
        db_session,
        owner_id=owner.id,
        provider=provider,
        credential=credential,
        status=status,
    )
    if provider == "openai":
        account.default_model = "gpt-6-sol"
    if in_proxy:
        assert account.default_model is not None
        fake_cliproxy.add_credential(credential, models=[account.default_model])
    return account


async def _check(
    db_session: AsyncSession,
    redis_client: Redis,
    fake_cliproxy: FakeCliproxy,
    *,
    now: datetime = _NOW,
) -> Any:
    return await check_llm_accounts(
        db_session,
        redis_client=redis_client,
        cliproxy=fake_cliproxy.client(),
        now=now,
    )


def _anthropic_usage(pct: float) -> tuple[int, str]:
    return 200, json.dumps({"five_hour": {"utilization": pct}, "seven_day": None})


@pytest.mark.usefixtures("pushes")
class TestUsage:
    @pytest.mark.parametrize(
        "status",
        [LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED],
    )
    async def test_signed_in_polled(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        status: LlmAccountStatus,
    ) -> None:
        fake_cliproxy.api_responses[_ANTHROPIC_USAGE] = _anthropic_usage(42)
        account = await _account(db_session, fake_cliproxy, status=status)
        account.rate_limit_resets_at = _NOW + timedelta(hours=1)
        await db_session.flush()

        result = await _check(db_session, redis_client, fake_cliproxy)

        await db_session.refresh(account)
        assert result.polled == [account.id]
        assert (account.usage_5h_pct, account.usage_checked_at) == (Decimal("42.00"), _NOW)

    @pytest.mark.parametrize(
        "status",
        [LlmAccountStatus.DISABLED, LlmAccountStatus.LOGIN_REQUIRED],
    )
    async def test_without_sign_in_skipped(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        status: LlmAccountStatus,
    ) -> None:
        await _account(db_session, fake_cliproxy, status=status)

        result = await _check(db_session, redis_client, fake_cliproxy)

        assert (result.polled, fake_cliproxy.api_calls) == ([], [])

    async def test_one_failure_does_not_stop_others(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        fake_cliproxy.api_responses[_ANTHROPIC_USAGE] = (401, "{}")
        fake_cliproxy.api_responses[_OPENAI_USAGE] = (
            200,
            json.dumps({"rate_limit": {"primary_window": {"used_percent": 7}}}),
        )
        await _account(db_session, fake_cliproxy)
        codex = await _account(db_session, fake_cliproxy, provider="openai")

        result = await _check(db_session, redis_client, fake_cliproxy)

        assert result.polled == [codex.id]

    async def test_expired_rate_limit_restored(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        account = await _account(db_session, fake_cliproxy, status=LlmAccountStatus.RATE_LIMITED)
        account.rate_limit_resets_at = _NOW - timedelta(minutes=1)
        await db_session.flush()

        result = await _check(db_session, redis_client, fake_cliproxy)

        await db_session.refresh(account)
        assert (result.restored, account.status) == ([account.id], LlmAccountStatus.ACTIVE)


class TestSignIn:
    @pytest.mark.parametrize("in_proxy", [True, False], ids=["requires_sign_in", "gone"])
    async def test_login_required_pushed_once(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        pushes: list[tuple[NotificationEvent, uuid.UUID]],
        in_proxy: bool,
    ) -> None:
        account = await _account(db_session, fake_cliproxy, in_proxy=in_proxy)
        if in_proxy:
            fake_cliproxy.credentials[str(account.cliproxy_credential)].requires_sign_in = True

        first = await _check(db_session, redis_client, fake_cliproxy)
        second = await _check(db_session, redis_client, fake_cliproxy)

        await db_session.refresh(account)
        assert account.status is LlmAccountStatus.LOGIN_REQUIRED
        assert (first.login_required, second.login_required) == ([account.id], [])
        assert pushes == [(NotificationEvent.LLM_LOGIN_REQUIRED, account.created_by)]
        assert fake_cliproxy.api_calls == []

    async def test_login_finished_during_check_kept(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        pushes: list[tuple[NotificationEvent, uuid.UUID]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = await make_user(db_session)
        account = await make_llm_account(
            db_session,
            owner_id=owner.id,
            status=LlmAccountStatus.LOGIN_REQUIRED,
        )
        cliproxy = fake_cliproxy.client()
        list_credentials = cliproxy.list_credentials

        async def listed_then_signed_in() -> Any:
            # Прокси уже отдал список, а вход аккаунта завершился сразу после.
            credentials = await list_credentials()
            account.status, account.cliproxy_credential = LlmAccountStatus.ACTIVE, _NEW_CREDENTIAL
            await db_session.commit()
            fake_cliproxy.add_credential(_NEW_CREDENTIAL)
            return credentials

        monkeypatch.setattr(cliproxy, "list_credentials", listed_then_signed_in)

        result = await check_llm_accounts(
            db_session,
            redis_client=redis_client,
            cliproxy=cliproxy,
            now=_NOW,
        )

        await db_session.refresh(account)
        assert (account.status, result.login_required, pushes) == (LlmAccountStatus.ACTIVE, [], [])

    async def test_expired_token(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        pushes: list[tuple[NotificationEvent, uuid.UUID]],
    ) -> None:
        fake_cliproxy.api_responses[_ANTHROPIC_USAGE] = (401, "{}")
        account = await _account(db_session, fake_cliproxy)
        account.usage_5h_pct = Decimal("42")
        await db_session.flush()
        first = await _check(db_session, redis_client, fake_cliproxy)
        second = await _check(db_session, redis_client, fake_cliproxy)
        await db_session.refresh(account)
        assert account.status is LlmAccountStatus.LOGIN_REQUIRED
        assert account.usage_5h_pct == Decimal("42")
        assert account.usage_checked_at is None
        assert account.usage_attempted_at == _NOW
        assert account.usage_error == "Требуется повторный вход в аккаунт"
        assert first.login_required == [account.id]
        assert second.login_required == []
        assert fake_cliproxy.refreshed == [account.cliproxy_credential]
        assert pushes == [(NotificationEvent.LLM_LOGIN_REQUIRED, account.created_by)]


@pytest.mark.usefixtures("pushes")
class TestProxy:
    async def test_down_only_restores(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        account = await _account(db_session, fake_cliproxy, status=LlmAccountStatus.RATE_LIMITED)
        account.rate_limit_resets_at = _NOW - timedelta(minutes=1)
        await db_session.flush()
        fake_cliproxy.down = True

        result = await _check(db_session, redis_client, fake_cliproxy)

        assert (result.restored, result.polled, result.login_required) == ([account.id], [], [])
        await db_session.refresh(account)
        assert account.usage_attempted_at == _NOW
        assert account.usage_error == "Прокси недоступен; лимиты не обновлены"

    async def test_expired_logins_cancelled(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        owner = await make_user(db_session)
        pending = await make_llm_account(
            db_session,
            owner_id=owner.id,
            status=LlmAccountStatus.LOGIN_REQUIRED,
        )
        start = await start_login(redis_client, fake_cliproxy.client(), pending, now=_NOW)

        later = _NOW + timedelta(hours=1)

        result = await _check(db_session, redis_client, fake_cliproxy, now=later)

        assert (result.cancelled_logins, fake_cliproxy.cancelled) == (1, [start.state])


class TestRequireLogin:
    @pytest.mark.parametrize(
        ("status", "changed"),
        [
            (LlmAccountStatus.ACTIVE, True),
            (LlmAccountStatus.RATE_LIMITED, True),
            (LlmAccountStatus.LOGIN_REQUIRED, False),
            (LlmAccountStatus.DISABLED, False),
        ],
    )
    async def test_compare_and_swap(
        self,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
        pushes: list[tuple[NotificationEvent, uuid.UUID]],
        status: LlmAccountStatus,
        changed: bool,
    ) -> None:
        account = await _account(db_session, fake_cliproxy, status=status)

        assert await require_login(db_session, account.id) is changed

        assert len(pushes) == int(changed)


@pytest.mark.usefixtures("pushes")
class TestModelAvailability:
    async def test_missing_model_disables_once(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None
        fake_cliproxy.credentials[account.cliproxy_credential].models = ["another-model"]
        result = await _check(db_session, redis_client, fake_cliproxy)
        assert result.disabled == [account.id]
        assert account.status is LlmAccountStatus.DISABLED
        assert account.default_model is not None and account.disabled_reason is not None
        assert account.default_model in account.disabled_reason
        assert fake_cliproxy.credentials[account.cliproxy_credential].disabled
        assert (await _check(db_session, redis_client, fake_cliproxy)).disabled == []
        # Прокси скрывает модели выключенной учётки: включение остаётся ручным.
        proxy = fake_cliproxy.client()
        await set_account_enabled(
            db_session=db_session, cliproxy=proxy, account=account, enabled=True, now=_NOW
        )
        enabled_status = await db_session.scalar(
            sa.select(LlmAccount.status).where(LlmAccount.id == account.id)
        )
        assert enabled_status is LlmAccountStatus.ACTIVE and account.disabled_reason is None
        assert (await _check(db_session, redis_client, fake_cliproxy)).disabled == [account.id]
        fake_cliproxy.credentials[account.cliproxy_credential].models = [account.default_model]
        await set_account_enabled(
            db_session=db_session, cliproxy=proxy, account=account, enabled=True, now=_NOW
        )
        assert (await _check(db_session, redis_client, fake_cliproxy)).disabled == []

    async def test_model_check_failure_keeps_enabled(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None

        async def unavailable(*args: Any, **kwargs: Any) -> list[str]:
            raise ExternalServiceError("Временный сбой", is_transient=True)

        monkeypatch.setattr("services.llm_account_checks.account_models", unavailable)
        result = await _check(db_session, redis_client, fake_cliproxy)
        assert result.disabled == []
        assert account.status is LlmAccountStatus.ACTIVE
        assert not fake_cliproxy.credentials[account.cliproxy_credential].disabled

    async def test_one_missing_model_does_not_stop_others(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        missing = await _account(db_session, fake_cliproxy)
        available = await _account(db_session, fake_cliproxy)
        assert missing.cliproxy_credential is not None
        fake_cliproxy.credentials[missing.cliproxy_credential].models = []
        fake_cliproxy.api_responses[_ANTHROPIC_USAGE] = _anthropic_usage(12)
        result = await _check(db_session, redis_client, fake_cliproxy)
        assert result.disabled == [missing.id]
        assert available.id in result.polled and available.status is LlmAccountStatus.ACTIVE

    async def test_changed_model_not_disabled(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None

        async def changed(*args: Any, **kwargs: Any) -> list[str]:
            account.default_model = "replacement-model"
            await db_session.flush()
            return ["replacement-model"]

        monkeypatch.setattr("services.llm_account_checks.account_models", changed)
        result = await _check(db_session, redis_client, fake_cliproxy)
        assert result.disabled == [] and account.status is LlmAccountStatus.ACTIVE

    async def test_disabled_proxy_snapshot_is_read_only(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None
        fake_cliproxy.credentials[account.cliproxy_credential].disabled = True
        fake_cliproxy.credentials[account.cliproxy_credential].models = []
        result = await _check(db_session, redis_client, fake_cliproxy)
        assert result.disabled == [] and account.disabled_reason is None
        assert account.status is LlmAccountStatus.ACTIVE
        assert ("GET", "/credentials/models") not in fake_cliproxy.requests
        assert ("PATCH", "/credentials/status") not in fake_cliproxy.requests

    async def test_stale_snapshot_keeps_manual_enable(
        self,
        db_session: AsyncSession,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None
        client = fake_cliproxy.client()
        current = (await client.list_credentials())[0]
        old_snapshot = replace(current, disabled=True)
        result = AccountsCheckResult()
        await _check_account(
            db_session=db_session,
            cliproxy=client,
            account=account,
            credential=old_snapshot,
            now=_NOW,
            result=result,
        )
        await db_session.refresh(account)
        assert account.status is LlmAccountStatus.ACTIVE
        assert not fake_cliproxy.credentials[account.cliproxy_credential].disabled
        assert result.disabled == []
        assert ("PATCH", "/credentials/status") not in fake_cliproxy.requests

    @pytest.mark.parametrize("proxy_disabled", [True, False])
    async def test_disable_error_keeps_checking_others(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
        proxy_disabled: bool,
    ) -> None:
        first = await _account(db_session, fake_cliproxy)
        second = await _account(db_session, fake_cliproxy)
        assert first.cliproxy_credential is not None
        first.created_at = _NOW - timedelta(hours=1)
        second.created_at = _NOW
        await db_session.commit()
        fake_cliproxy.credentials[first.cliproxy_credential].disabled = proxy_disabled
        fake_cliproxy.credentials[first.cliproxy_credential].models = []
        fake_cliproxy.api_responses[_ANTHROPIC_USAGE] = _anthropic_usage(5)
        calls: list[str] = []

        async def fail_disable(
            _self: CliproxyManagementClient,
            credential: str,
            *,
            disabled: bool,
        ) -> None:
            calls.append(credential)
            raise ExternalServiceError("Временный сбой отключения", is_transient=True)

        async def cancel(*args: Any, **kwargs: Any) -> int:
            return 3

        monkeypatch.setattr(CliproxyManagementClient, "set_credential_disabled", fail_disable)
        monkeypatch.setattr("services.llm_account_checks.cancel_expired_logins", cancel)
        result = await _check(db_session, redis_client, fake_cliproxy)
        assert second.id in result.polled
        assert result.cancelled_logins == 3
        assert result.disabled == ([] if proxy_disabled else [first.id])
        assert calls == ([] if proxy_disabled else [first.cliproxy_credential])
        expected = LlmAccountStatus.ACTIVE if proxy_disabled else LlmAccountStatus.DISABLED
        assert first.status is expected

    @pytest.mark.parametrize("applied_before_error", [True, False])
    async def test_disable_retry_keeps_account_out_of_routes(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
        applied_before_error: bool,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None
        fallback = await make_llm_account(
            db_session,
            owner_id=account.created_by,
            credential="fallback",
            default_model="claude-opus-5-5",
        )
        fake_cliproxy.add_credential("fallback")
        fake_cliproxy.credentials[account.cliproxy_credential].models = []
        fake_cliproxy.api_responses[_ANTHROPIC_USAGE] = _anthropic_usage(5)
        original = CliproxyManagementClient.set_credential_disabled
        calls: list[str] = []

        async def uncertain(
            client: CliproxyManagementClient,
            credential: str,
            *,
            disabled: bool,
        ) -> None:
            calls.append(credential)
            if len(calls) == 1:
                if applied_before_error:
                    await original(client, credential, disabled=disabled)
                raise ExternalServiceError("Ответ отключения потерян", is_transient=True)
            await original(client, credential, disabled=disabled)

        monkeypatch.setattr(CliproxyManagementClient, "set_credential_disabled", uncertain)
        first = await _check(db_session, redis_client, fake_cliproxy)
        assert first.disabled == [account.id]
        assert account.status is LlmAccountStatus.DISABLED and account.disabled_reason
        task = await make_task(db_session, created_by=account.created_by, llm_account_id=account.id)
        await db_session.commit()
        router = TaskAccountRouter(
            db_session=db_session,
            redis_client=redis_client,
            task=task,
            cliproxy=fake_cliproxy.client(),
            clock=lambda: _NOW,
        )
        assert (await router.route(effort=None, node_type=None)).account_id == fallback.id
        second = await _check(db_session, redis_client, fake_cliproxy)
        assert second.disabled == []
        assert fake_cliproxy.credentials[account.cliproxy_credential].disabled
        assert len(calls) == (1 if applied_before_error else 2)
        assert account.status is LlmAccountStatus.DISABLED

    async def test_pending_sync_does_not_undo_manual_enable(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        fake_cliproxy: FakeCliproxy,
    ) -> None:
        account = await _account(db_session, fake_cliproxy)
        assert account.cliproxy_credential is not None
        fake_cliproxy.credentials[account.cliproxy_credential].models = []
        await _check(db_session, redis_client, fake_cliproxy)
        client = fake_cliproxy.client()
        snapshot = replace((await client.list_credentials())[0], disabled=False)
        await set_account_enabled(
            db_session=db_session,
            cliproxy=client,
            account=account,
            enabled=True,
            now=_NOW,
        )
        calls_before = fake_cliproxy.requests.count(("PATCH", "/credentials/status"))
        await _sync_automatic_disable(
            db_session=db_session,
            cliproxy=client,
            account=account,
            credential=snapshot,
        )
        await db_session.refresh(account)
        assert account.status is LlmAccountStatus.ACTIVE and account.disabled_reason is None
        assert not fake_cliproxy.credentials[account.cliproxy_credential].disabled
        assert fake_cliproxy.requests.count(("PATCH", "/credentials/status")) == calls_before
