"""Секреты личного подключения и совместимость со старой серверной настройкой."""

import os

from db.models.chats import SlackConnection
from services.crypto import decrypt


def connection_token(connection: SlackConnection) -> str:
    if connection.token_encrypted:
        return decrypt(connection.token_encrypted)
    return os.environ.get("SLACK_USER_TOKEN", "")


def connection_secret(connection: SlackConnection) -> str:
    if connection.signing_secret_encrypted:
        return decrypt(connection.signing_secret_encrypted)
    return os.environ.get("SLACK_SIGNING_SECRET", "")
