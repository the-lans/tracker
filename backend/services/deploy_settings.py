"""
Сохранение общих настроек Telegram без раскрытия секрета.
"""

import re
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.settings import SystemSettings
from services.crypto import encrypt
from services.deploy_templates import DEFAULT_TEMPLATES, validate_template
from services.errors import ValidationError
from services.system_settings import get_system_settings

MAX_CHANNEL_LENGTH = 128
_CHANNEL_PATTERN = re.compile(r"(?:-?\d+|@[A-Za-z0-9_]{5,})")
_BOT_TOKEN_PATTERN = re.compile(r"\d+:[A-Za-z0-9_-]{20,200}")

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
    channel = (update.channel or "").strip() or None
    if channel and not _CHANNEL_PATTERN.fullmatch(channel):
        raise ValidationError("Укажите числовой идентификатор канала или @имя_канала")
    token = (update.token or "").strip()
    if token and not _BOT_TOKEN_PATTERN.fullmatch(token):
        raise ValidationError("Неверный формат токена Telegram-бота")
    settings = await get_system_settings(db_session)
    settings.deploy_telegram_enabled = update.enabled
    settings.deploy_telegram_waiting_enabled = update.waiting_enabled
    settings.deploy_telegram_channel = channel
    settings.deploy_telegram_templates = update.templates
    if update.clear_token:
        settings.deploy_telegram_token_encrypted = None
    if token:
        settings.deploy_telegram_token_encrypted = encrypt(token)
    await db_session.commit()
    logger.info("deploy_telegram_settings_updated", enabled=update.enabled)
    return settings
