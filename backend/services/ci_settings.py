"""
Доступные настройки CI по собственным подключённым аккаунтам.
"""

from __future__ import annotations

from http import HTTPStatus

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.cliproxy import CliproxyManagementClient, CliproxyRequestError, open_cliproxy_client
from db.models.enums import LlmAccountStatus, ReasoningEffort
from db.models.llm import LlmAccount
from db.models.users import User
from services.errors import ValidationError
from services.llm_accounts import account_models
from services.llm_providers import PROVIDERS, get_provider

logger = get_logger("ci_settings")


class CiProviderOption(BaseModel):
    id: str
    label: str
    models: list[str]
    efforts: list[ReasoningEffort]


async def ci_account_models(proxy: CliproxyManagementClient, account: LlmAccount) -> list[str]:
    try:
        return await account_models(proxy, account)
    except CliproxyRequestError as exc:
        if exc.response_status != HTTPStatus.NOT_FOUND:
            raise
        logger.warning("ci_account_credential_missing", account_id=str(account.id))
        return []


async def ci_options(
    db: AsyncSession,
    *,
    user: User,
    provider_id: str | None = None,
) -> list[CiProviderOption]:
    accounts = (
        await db.scalars(
            sa.select(LlmAccount).where(
                LlmAccount.created_by == user.id,
                LlmAccount.provider.in_([provider_id] if provider_id else list(PROVIDERS)),
                LlmAccount.status.in_((LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED)),
                LlmAccount.cliproxy_credential.is_not(None),
            )
        )
    ).all()
    if not accounts:
        return []
    models: dict[str, set[str]] = {}
    async with open_cliproxy_client() as proxy:
        for account in accounts:
            models.setdefault(account.provider, set()).update(
                await ci_account_models(proxy, account)
            )
    return [
        CiProviderOption(
            id=provider.id,
            label=provider.label,
            models=sorted(models[provider.id]),
            efforts=list(dict.fromkeys(provider.effort_levels.values())),
        )
        for provider in PROVIDERS.values()
        if models.get(provider.id)
    ]


async def validate_ci_settings(
    *,
    db: AsyncSession,
    user: User,
    provider: str,
    model: str,
    effort: ReasoningEffort,
) -> None:
    entry = get_provider(provider)
    if effort not in entry.effort_levels.values():
        raise ValidationError("Провайдер не поддерживает выбранный уровень рассуждений")
    options = await ci_options(db, user=user, provider_id=provider)
    if not any(option.id == provider and model in option.models for option in options):
        raise ValidationError("Модель недоступна в подключённых аккаунтах выбранного провайдера")
