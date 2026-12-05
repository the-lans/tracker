"""
Одноразовая привязка личного чата к сохранённому Telegram-боту.
"""

import asyncio
import hashlib
import secrets
import time

from sqlalchemy.ext.asyncio import AsyncSession

from clients.telegram import TelegramClient, TelegramError
from db.models.settings import SystemSettings
from services.crypto import DecryptionError, decrypt
from services.errors import ConflictError, ExternalServiceError, ValidationError
from services.system_settings import get_system_settings

BINDING_TTL_SECONDS = 600
START_PREFIX = "tracker_"
BINDING_TOKEN_BYTES = 24


def pending_binding() -> dict[str, object]:
    now = int(time.time())
    return {
        "code": secrets.token_urlsafe(BINDING_TOKEN_BYTES),
        "created_at": now,
        "expires_at": now + BINDING_TTL_SECONDS,
    }


def current_bot_username(settings: SystemSettings) -> str | None:
    """
    Не выдаём изменённого старой версией получателя за подтверждённую привязку.
    """
    binding = settings.deploy_telegram_binding or {}
    if (settings.deploy_telegram_channel or binding.get("chat_id")) and (
        binding.get("chat_id") != settings.deploy_telegram_channel
        or binding.get("token_digest") != token_digest(settings)
    ):
        return None
    return settings.deploy_telegram_bot_username


def token_digest(settings: SystemSettings) -> str:
    return hashlib.sha256((settings.deploy_telegram_token_encrypted or "").encode()).hexdigest()


def binding_url(settings: SystemSettings) -> str | None:
    bot = current_bot_username(settings)
    binding = settings.deploy_telegram_binding or {}
    expires = binding.get("expires_at")
    code = binding.get("code")
    if bot and isinstance(code, str) and isinstance(expires, int) and expires > time.time():
        return TelegramClient.bot_url(bot, start_payload=START_PREFIX + code)
    return None


def saved_client(settings: SystemSettings) -> TelegramClient:
    if not settings.deploy_telegram_token_encrypted:
        raise ValidationError("Сначала сохраните токен бота")
    try:
        return TelegramClient(decrypt(settings.deploy_telegram_token_encrypted))
    except (DecryptionError, ValueError):
        raise ValidationError("Не удалось прочитать токен бота. Сохраните его заново") from None


async def start_binding(db_session: AsyncSession) -> SystemSettings:
    settings = await get_system_settings(db_session)
    await db_session.refresh(settings, with_for_update=True)
    if not current_bot_username(settings):
        raise ValidationError("Сначала сохраните имя бота в поле получателя")
    saved_client(settings)
    binding = pending_binding()
    if settings.deploy_telegram_channel:
        binding.update(
            {
                key: (settings.deploy_telegram_binding or {}).get(key)
                for key in ("chat_id", "chat_username", "token_digest")
            }
        )
    settings.deploy_telegram_binding = binding
    await db_session.commit()
    return settings


async def confirm_binding(db_session: AsyncSession) -> SystemSettings:
    settings = await get_system_settings(db_session)
    binding = dict(settings.deploy_telegram_binding or {})
    if not current_bot_username(settings):
        raise ValidationError("Для этого получателя привязка не требуется")
    if not binding.get("code"):
        if settings.deploy_telegram_channel:
            return settings
        raise ValidationError("Создайте ссылку для привязки")
    if binding_url(settings) is None:
        raise ValidationError("Ссылка истекла. Создайте новую ссылку для привязки")
    code, created, expires = (
        binding.get("code"),
        binding.get("created_at"),
        binding.get("expires_at"),
    )
    if not isinstance(code, str) or not isinstance(created, int) or not isinstance(expires, int):
        raise ValidationError("Создайте новую ссылку для привязки")
    encrypted = settings.deploy_telegram_token_encrypted
    bot = settings.deploy_telegram_bot_username
    client = saved_client(settings)
    try:
        updates = await asyncio.to_thread(client.get_updates)
    except TelegramError as exc:
        raise ExternalServiceError(str(exc), is_transient=False) from None
    try:
        chat = client.find_start_chat(
            updates, START_PREFIX + code, earliest=created, latest=expires
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    await db_session.refresh(settings, with_for_update=True)
    if (
        settings.deploy_telegram_token_encrypted != encrypted
        or settings.deploy_telegram_bot_username != bot
        or settings.deploy_telegram_binding != binding
    ):
        raise ConflictError("Настройки изменились. Повторите привязку")
    if binding_url(settings) is None:
        raise ValidationError("Ссылка истекла. Создайте новую ссылку для привязки")
    if chat:
        settings.deploy_telegram_channel = chat[0]
        settings.deploy_telegram_binding = {
            "chat_id": chat[0],
            "chat_username": chat[1],
            "token_digest": token_digest(settings),
        }
        await db_session.commit()
    return settings
