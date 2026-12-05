"""
Сохранение общих настроек Telegram без раскрытия секрета.
"""

import asyncio
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.telegram import TelegramClient, TelegramError
from db.models.settings import SystemSettings
from services.crypto import DecryptionError, decrypt, encrypt
from services.deploy_telegram_binding import current_bot_username, pending_binding
from services.deploy_templates import DEFAULT_TEMPLATES, validate_template
from services.errors import ConflictError, ExternalServiceError, ValidationError
from services.system_settings import get_system_settings

logger = get_logger("deploy_settings")


@dataclass(frozen=True, slots=True)
class DeploySettingsUpdate:
    enabled: bool
    waiting_enabled: bool
    channel: str | None
    templates: dict[str, str]
    token: str | None
    clear_token: bool


def checked_templates(templates: dict[str, str]) -> None:
    if templates.keys() != DEFAULT_TEMPLATES.keys():
        raise ValidationError("Нужны шаблоны начала, ожидания, успеха и ошибки")
    try:
        for template in templates.values():
            validate_template(template)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


async def update_deploy_settings(
    db_session: AsyncSession,
    *,
    update: DeploySettingsUpdate,
) -> SystemSettings:
    checked_templates(update.templates)
    token = (update.token or "").strip()
    try:
        recipient = TelegramClient.parse_recipient(update.channel)
        if token:
            TelegramClient.validate_token(token)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    channel = recipient.value if recipient else None
    settings = await get_system_settings(db_session)
    previous_token = settings.deploy_telegram_token_encrypted
    stored_bot = settings.deploy_telegram_bot_username
    previous_bot = current_bot_username(settings)
    previous_target = previous_bot or settings.deploy_telegram_channel
    unchanged = (
        (channel or "").casefold() == (previous_target or "").casefold()
        and not token
        and not update.clear_token
        and (recipient is None or recipient.kind != "username" or previous_bot is not None)
    )
    bot_name = previous_bot if unchanged else None
    effective_token = token
    if not unchanged and recipient and recipient.kind == "username":
        if not effective_token and previous_token and not update.clear_token:
            try:
                effective_token = decrypt(previous_token)
            except DecryptionError:
                raise ValidationError("Сохраните токен бота заново") from None
        if effective_token:
            try:
                resolved = await asyncio.to_thread(
                    TelegramClient(effective_token).resolve_recipient, recipient.value
                )
            except TelegramError as exc:
                raise ExternalServiceError(str(exc), is_transient=False) from None
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            bot_name = resolved.value if resolved.kind == "bot" else None
            channel = resolved.value
        elif (
            update.clear_token and recipient.value.casefold() == (previous_target or "").casefold()
        ):
            bot_name = previous_bot
        else:
            raise ValidationError("Для получателя по имени сначала укажите токен бота")
    await db_session.refresh(settings, with_for_update=True)
    if (
        settings.deploy_telegram_token_encrypted != previous_token
        or settings.deploy_telegram_bot_username != stored_bot
    ):
        raise ConflictError("Настройки бота изменились. Обновите страницу")
    if bot_name:
        if not unchanged:
            settings.deploy_telegram_channel = None
            settings.deploy_telegram_binding = pending_binding() if effective_token else None
        settings.deploy_telegram_bot_username = bot_name
    else:
        settings.deploy_telegram_channel = channel
        settings.deploy_telegram_bot_username = None
        settings.deploy_telegram_binding = None
    settings.deploy_telegram_enabled = update.enabled
    settings.deploy_telegram_waiting_enabled = update.waiting_enabled
    settings.deploy_telegram_templates = update.templates
    if update.clear_token:
        settings.deploy_telegram_token_encrypted = None
    if token:
        settings.deploy_telegram_token_encrypted = encrypt(token)
    await db_session.commit()
    logger.info("deploy_telegram_settings_updated", enabled=update.enabled)
    return settings
