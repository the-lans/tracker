"""
Состояние LLM-аккаунтов по данным прокси (разделы 16.2, 19.5, 19.7 ТЗ).

`check_llm_accounts` — тело периодической `check_llm_account_limits`: вернуть
в `active` аккаунты с истёкшим окном лимита, опросить расход окон у
аккаунтов со входом, перевести в `login_required` аккаунты, учётке которых
прокси требует повторного входа (или учётки в прокси больше нет), и
отменить незавершённые входы старше 5 минут. Сбой одного аккаунта не
останавливает остальные.

`require_login` — переход в `login_required` по compare-and-swap статуса с
уведомлением владельца (раздел 18.2); его же вызывает воркер, когда
провайдер отклонил вход посреди хода.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import sqlalchemy as sa

from app_logging.config import get_logger
from db.models.enums import LlmAccountStatus
from db.models.llm import LlmAccount
from services.errors import ExternalServiceError
from services.llm_account_login import cancel_expired_logins
from services.llm_accounts import account_models, restore_expired_rate_limits
from services.llm_providers import get_provider
from services.llm_usage import (
    USAGE_LOGIN_REQUIRED_MESSAGE,
    USAGE_PROXY_UNAVAILABLE_MESSAGE,
    managed_limit_write,
    record_usage_failure,
    refresh_account_usage,
    turns_since_usage_check,
)
from services.notifications import NotificationEvent, notify_user_event

if TYPE_CHECKING:
    from datetime import datetime

    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from clients.cliproxy import CliproxyManagementClient, Credential

logger = get_logger("llm_account_checks")

# Аккаунты со входом: их расход и вход сверяются с прокси.
_SIGNED_IN_STATUSES = (LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED)


@dataclass(slots=True)
class AccountsCheckResult:
    restored: list[uuid.UUID] = field(default_factory=list)
    polled: list[uuid.UUID] = field(default_factory=list)
    login_required: list[uuid.UUID] = field(default_factory=list)
    cancelled_logins: int = 0
    disabled: list[uuid.UUID] = field(default_factory=list)


async def require_login(db_session: AsyncSession, account_id: uuid.UUID) -> bool:
    """
    `active`/`rate_limited` → `login_required`; True — переход выполнен этим вызовом.
    """
    stmt = (
        sa.update(LlmAccount)
        .where(LlmAccount.id == account_id, LlmAccount.status.in_(_SIGNED_IN_STATUSES))
        .values(status=LlmAccountStatus.LOGIN_REQUIRED)
        .returning(LlmAccount.created_by, LlmAccount.label)
    )
    changed = (await db_session.execute(stmt)).one_or_none()
    await db_session.commit()
    if changed is None:
        return False
    owner_id, label = changed
    logger.info("llm_account_login_required", account_id=str(account_id))
    await notify_user_event(
        db_session,
        event=NotificationEvent.LLM_LOGIN_REQUIRED,
        user_id=owner_id,
        detail=f"Войдите в LLM-аккаунт «{label}» заново",
    )
    return True


async def _signed_in_accounts(db_session: AsyncSession) -> list[LlmAccount]:
    stmt = (
        sa.select(LlmAccount)
        .where(
            sa.or_(
                LlmAccount.status.in_(_SIGNED_IN_STATUSES),
                sa.and_(
                    LlmAccount.status == LlmAccountStatus.DISABLED,
                    LlmAccount.disabled_reason.is_not(None),
                ),
            ),
            LlmAccount.cliproxy_credential.is_not(None),
        )
        .order_by(LlmAccount.created_at, LlmAccount.id)
    )
    return list((await db_session.execute(stmt)).scalars())


async def _disable_missing_model(
    *,
    db_session: AsyncSession,
    cliproxy: CliproxyManagementClient,
    account: LlmAccount,
    now: datetime,
) -> bool:
    model, credential = account.default_model, account.cliproxy_credential
    if not model or not credential:
        return False
    try:
        if model in await account_models(cliproxy, account):
            return False
        # Пока шёл запрос, пользователь мог сменить модель или отключить аккаунт.
        locked = await db_session.scalar(
            sa.select(LlmAccount)
            .where(LlmAccount.id == account.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None or locked.status not in _SIGNED_IN_STATUSES:
            return True
        if locked.default_model != model or locked.cliproxy_credential != credential:
            return False
        reason = f"Модель {model} недоступна для этой учётной записи"
        # Статус и причина — сохранённое намерение; маршрут закрыт до сетевого вызова.
        async with managed_limit_write(db_session):
            locked.status = LlmAccountStatus.DISABLED
            locked.disabled_reason = reason
        await db_session.commit()
    except ExternalServiceError as exc:
        logger.warning(
            "llm_model_availability_check_failed", account_id=str(account.id), error=exc.message
        )
        return False
    logger.warning("llm_account_model_unavailable", account_id=str(account.id), model=model)
    return True


async def _sync_automatic_disable(
    *,
    db_session: AsyncSession,
    cliproxy: CliproxyManagementClient,
    account: LlmAccount,
    credential: Credential | None,
) -> None:
    if credential is None:
        return
    locked = await db_session.scalar(
        sa.select(LlmAccount)
        .where(LlmAccount.id == account.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    try:
        if (
            locked is None
            or locked.status is not LlmAccountStatus.DISABLED
            or not locked.disabled_reason
            or locked.cliproxy_credential != credential.name
        ):
            return
        if not credential.disabled:
            await cliproxy.set_credential_disabled(credential.name, disabled=True)
    except ExternalServiceError as exc:
        # Намерение остаётся в БД; следующий проход повторит синхронизацию.
        logger.warning(
            "llm_account_disable_sync_failed", account_id=str(account.id), error=exc.message
        )
    finally:
        await db_session.commit()


async def _check_account(
    *,
    db_session: AsyncSession,
    cliproxy: CliproxyManagementClient,
    account: LlmAccount,
    credential: Credential | None,
    now: datetime,
    result: AccountsCheckResult,
) -> None:
    if account.status is LlmAccountStatus.DISABLED and account.disabled_reason:
        await _sync_automatic_disable(
            db_session=db_session,
            cliproxy=cliproxy,
            account=account,
            credential=credential,
        )
        return
    if credential is None or credential.requires_sign_in:
        if await record_usage_failure(
            db_session=db_session,
            account=account,
            credential_name=account.cliproxy_credential,
            now=now,
            message=USAGE_LOGIN_REQUIRED_MESSAGE,
            requires_login=True,
        ):
            result.login_required.append(account.id)
        return
    if credential.disabled:
        # Снимок мог устареть после ручного включения. По нему не меняем статус;
        # каталог выключенной учётки также не подтверждает отсутствие модели.
        return
    if await _disable_missing_model(
        db_session=db_session, cliproxy=cliproxy, account=account, now=now
    ):
        if account.status is LlmAccountStatus.DISABLED and account.disabled_reason:
            result.disabled.append(account.id)
            await _sync_automatic_disable(
                db_session=db_session,
                cliproxy=cliproxy,
                account=account,
                credential=credential,
            )
        return
    snapshot = await refresh_account_usage(
        cliproxy=cliproxy,
        account=account,
        db_session=db_session,
        auth_index=credential.auth_index,
        now=now,
        turns=await turns_since_usage_check(db_session, account),
    )
    if account.status is LlmAccountStatus.LOGIN_REQUIRED:
        result.login_required.append(account.id)
    await db_session.commit()
    if snapshot is not None:
        result.polled.append(account.id)


async def check_llm_accounts(
    db_session: AsyncSession,
    *,
    redis_client: Redis,
    cliproxy: CliproxyManagementClient,
    now: datetime,
) -> AccountsCheckResult:
    result = AccountsCheckResult(restored=await restore_expired_rate_limits(db_session, now=now))
    # Аккаунты — до списка учёток: вход, завершившийся между двумя запросами, в
    # сверку не попадёт, а не окажется «без учётки в прокси».
    accounts = await _signed_in_accounts(db_session)
    try:
        listed = await cliproxy.list_credentials()
    except ExternalServiceError as exc:
        # Без прокси сверять нечего: окна лимита уже восстановлены по времени.
        logger.warning("llm_accounts_check_proxy_unavailable", error=exc.message)
        for account in accounts:
            if get_provider(account.provider).usage_source is not None:
                await record_usage_failure(
                    db_session=db_session,
                    account=account,
                    credential_name=account.cliproxy_credential,
                    now=now,
                    message=USAGE_PROXY_UNAVAILABLE_MESSAGE,
                )
        await db_session.commit()
        return result
    credentials = {credential.name: credential for credential in listed}
    for account in accounts:
        await _check_account(
            db_session=db_session,
            cliproxy=cliproxy,
            account=account,
            credential=credentials.get(str(account.cliproxy_credential)),
            now=now,
            result=result,
        )
    result.cancelled_logins = await cancel_expired_logins(redis_client, cliproxy, now=now)
    return result


async def poll_account_usage(
    db_session: AsyncSession,
    cliproxy: CliproxyManagementClient,
    account: LlmAccount,
    *,
    now: datetime,
) -> None:
    """Ручной опрос и опрос после входа с теми же правилами, что у фонового."""
    if account.cliproxy_credential is None:
        return
    if get_provider(account.provider).usage_source is None:
        return
    try:
        credentials = await cliproxy.list_credentials()
    except ExternalServiceError:
        await record_usage_failure(
            db_session=db_session,
            account=account,
            credential_name=account.cliproxy_credential,
            now=now,
            message=USAGE_PROXY_UNAVAILABLE_MESSAGE,
        )
        raise
    credential = next(
        (item for item in credentials if item.name == account.cliproxy_credential), None
    )
    await _check_account(
        db_session=db_session,
        cliproxy=cliproxy,
        account=account,
        credential=credential,
        now=now,
        result=AccountsCheckResult(),
    )
