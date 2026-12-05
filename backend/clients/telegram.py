"""
Общий клиент Telegram Bot API, доступный также автономному процессу деплоя.
Только стандартная библиотека; без автоматических повторов отправки.
"""

import http.client
import json

TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 65536


class TelegramError(Exception):
    """Безопасное сообщение об ошибке без токена и сырого ответа Telegram."""


class TelegramClient:
    def __init__(self, token: str, *, timeout: float = TELEGRAM_TIMEOUT_SECONDS) -> None:
        self._token = token
        self.timeout = timeout

    def send_message(self, channel: str, message: str) -> None:
        # http.client не журналирует URL с токеном и не следует перенаправлениям.
        connection = http.client.HTTPSConnection(TELEGRAM_HOST, timeout=self.timeout)
        try:
            connection.request(
                "POST",
                f"/bot{self._token}/sendMessage",
                body=json.dumps(
                    {
                        "chat_id": channel,
                        "text": message,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            status = response.status
            body = response.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException):
            raise TelegramError(
                "Не удалось подтвердить отправку в Telegram. "
                "Проверьте канал перед повторной попыткой"
            ) from None
        finally:
            connection.close()
        if status == 401:
            raise TelegramError("Telegram отклонил токен бота. Сохраните действующий токен")
        if status in (400, 403):
            raise TelegramError(
                "Telegram отклонил сообщение. Проверьте канал и право бота публиковать сообщения",
            )
        if status == 429:
            raise TelegramError("Telegram ограничил частоту отправки. Повторите проверку позже")
        try:
            result = json.loads(body) if len(body) <= MAX_RESPONSE_BYTES else None
        except (ValueError, UnicodeError):
            result = None
        if not 200 <= status < 300 or not isinstance(result, dict) or result.get("ok") is not True:
            raise TelegramError(
                "Telegram не подтвердил отправку сообщения. "
                "Проверьте канал перед повторной попыткой"
            )
