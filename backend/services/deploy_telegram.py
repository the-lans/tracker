"""
Проверка доставки шаблона через сохранённые настройки Telegram.
"""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from clients.telegram import TelegramClient, TelegramError
from services.crypto import DecryptionError, decrypt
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
    if not channel or not encrypted:
        raise ValidationError("Сначала сохраните токен бота и канал получателя")
    try:
        token = decrypt(encrypted)
    except DecryptionError:
        raise ValidationError("Не удалось прочитать токен бота. Сохраните его заново") from None
    # Проверка разрешена и при выключенных автоматических уведомлениях.
    client = TelegramClient(token)
    try:
        await asyncio.to_thread(client.send_message, channel, message)
    except TelegramError as exc:
        raise ExternalServiceError(str(exc), is_transient=False) from None
