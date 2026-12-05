"""
Проверка доставки шаблона через сохранённые настройки Telegram.
"""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from clients.telegram import TelegramError
from services.deploy_telegram_binding import saved_client
from services.deploy_templates import VARIABLES, render_template
from services.errors import ExternalServiceError, ValidationError
from services.system_settings import get_system_settings

TEST_PREFIX = "🧪 Тестовое уведомление\n"


async def send_test_message(db_session: AsyncSession, *, template: str) -> None:
    try:
        message = render_template(
            template, {key: value[1] for key, value in VARIABLES.items()}, prefix=TEST_PREFIX
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    settings = await get_system_settings(db_session)
    channel = settings.deploy_telegram_channel
    encrypted = settings.deploy_telegram_token_encrypted
    if not channel and settings.deploy_telegram_bot_username:
        raise ValidationError("Сначала привяжите личный чат к боту по ссылке в настройках")
    if not channel or not encrypted:
        raise ValidationError("Сначала сохраните токен бота и канал получателя")
    # Проверка разрешена и при выключенных автоматических уведомлениях.
    client = saved_client(settings)
    try:
        await asyncio.to_thread(client.send_message, channel, message)
    except TelegramError as exc:
        raise ExternalServiceError(str(exc), is_transient=False) from None
