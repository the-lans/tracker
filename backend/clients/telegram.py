"""
Общий клиент Telegram Bot API, доступный также автономному процессу деплоя.
Только стандартная библиотека; без автоматических повторов отправки.
"""

import http.client
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

MAX_RECIPIENT_LENGTH = 128
_TOKEN_PATTERN = re.compile(r"\d+:[A-Za-z0-9_-]{20,200}")
_USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{5,32}")
_START_PAYLOAD_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")

TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 65536
MAX_UPDATE_RESPONSE_BYTES = 2_000_000
MAX_UPDATES = 100


class TelegramError(Exception):
    """
    Безопасное сообщение об ошибке без токена и сырого ответа Telegram.
    """


@dataclass(frozen=True, slots=True)
class TelegramRecipient:
    kind: Literal["chat", "username", "bot"]
    value: str


class TelegramClient:
    def __init__(self, token: str, *, timeout: float = TELEGRAM_TIMEOUT_SECONDS) -> None:
        self.validate_token(token)
        self._token = token
        self.timeout = timeout

    @staticmethod
    def validate_token(token: str) -> None:
        if not _TOKEN_PATTERN.fullmatch(token):
            raise ValueError("Неверный формат токена Telegram-бота")

    @staticmethod
    def parse_recipient(value: str | None) -> TelegramRecipient | None:
        target = (value or "").strip()
        if not target:
            return None
        if len(target) <= MAX_RECIPIENT_LENGTH and re.fullmatch(r"-?\d+", target):
            return TelegramRecipient("chat", target)
        name = target.removeprefix("@")
        if _USERNAME_PATTERN.fullmatch(name):
            return TelegramRecipient("username", "@" + name)
        raise ValueError("Укажите ID чата или @имя_бота")

    def resolve_recipient(self, value: str) -> TelegramRecipient:
        recipient = self.parse_recipient(value)
        if recipient is None:
            raise ValueError("Укажите получателя")
        if recipient.kind == "chat":
            return recipient
        me = self.get_me()
        username = me.get("username")
        primary = (
            username
            if isinstance(username, str) and _USERNAME_PATTERN.fullmatch(username)
            else None
        )
        active_names = me.get("active_usernames")
        names = active_names if isinstance(active_names, list) else []
        if primary:
            names = [primary, *names]
        if any(
            isinstance(name, str)
            and _USERNAME_PATTERN.fullmatch(name)
            and ("@" + name).casefold() == recipient.value.casefold()
            for name in names
        ):
            return TelegramRecipient("bot", "@" + primary if primary else recipient.value)
        chat = self.get_chat(recipient.value)
        if chat.get("type") not in ("channel", "supergroup", "group"):
            raise ValueError("Имя бота не соответствует сохранённому токену")
        return TelegramRecipient("chat", recipient.value)

    @staticmethod
    def bot_url(username: str, *, start_payload: str | None = None) -> str:
        name = username.removeprefix("@")
        if not _USERNAME_PATTERN.fullmatch(name):
            raise ValueError("Некорректное имя Telegram-бота")
        url = f"https://t.me/{name}"
        if start_payload is not None:
            if not _START_PAYLOAD_PATTERN.fullmatch(start_payload):
                raise ValueError("Некорректный параметр запуска Telegram-бота")
            url += "?start=" + start_payload
        return url

    @staticmethod
    def find_start_chat(
        updates: list[dict[str, Any]],
        start_payload: str,
        *,
        earliest: int,
        latest: int,
    ) -> tuple[str, str | None] | None:
        chats: dict[str, str | None] = {}
        for update in updates:
            message = update.get("message")
            if not isinstance(message, dict) or message.get("text") != "/start " + start_payload:
                continue
            chat = message.get("chat", {})
            sender = message.get("from", {})
            date = message.get("date")
            if not isinstance(chat, dict) or not isinstance(sender, dict):
                continue
            if chat.get("type") != "private" or sender.get("is_bot") is not False:
                continue
            if not isinstance(date, int) or not earliest <= date <= latest:
                continue
            chat_id = chat.get("id")
            if not isinstance(chat_id, int) or chat_id <= 0 or sender.get("id") != chat_id:
                continue
            username = chat.get("username")
            chats[str(chat_id)] = username if isinstance(username, str) else None
        if len(chats) > 1:
            raise ValueError("Ссылка использована в нескольких чатах. Создайте новую ссылку")
        if not chats and len(updates) >= MAX_UPDATES:
            raise ValueError(
                "Очередь обновлений бота заполнена. Укажите ID чата "
                "или используйте отдельного бота для уведомлений"
            )
        return next(iter(chats.items()), None)

    def send_message(self, recipient: str, message: str) -> None:
        target = self.parse_recipient(recipient)
        if target is None:
            raise TelegramError("Укажите получателя")
        self._request(
            "sendMessage",
            {
                "chat_id": target.value,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    def get_me(self) -> dict[str, Any]:
        result = self._request("getMe", {})
        if not isinstance(result, dict):
            raise TelegramError("Telegram вернул некорректные данные бота")
        return result

    def get_chat(self, chat_id: str) -> dict[str, Any]:
        result = self._request("getChat", {"chat_id": chat_id})
        if not isinstance(result, dict):
            raise TelegramError("Telegram вернул некорректные данные чата")
        return result

    def get_updates(self) -> list[dict[str, Any]]:
        # Без offset: не подтверждаем и не удаляем обновления других обработчиков.
        result = self._request(
            "getUpdates",
            {"timeout": 0, "limit": MAX_UPDATES},
            max_response_bytes=MAX_UPDATE_RESPONSE_BYTES,
        )
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise TelegramError("Telegram вернул некорректные обновления")
        return result

    def _request(
        self, method: str, payload: dict[str, Any], *, max_response_bytes: int = MAX_RESPONSE_BYTES
    ) -> Any:
        # http.client не журналирует URL с токеном и не следует перенаправлениям.
        connection = http.client.HTTPSConnection(TELEGRAM_HOST, timeout=self.timeout)
        try:
            connection.request(
                "POST",
                f"/bot{self._token}/{method}",
                body=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            status = response.status
            body = response.read(max_response_bytes + 1)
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
        if status == 409:
            raise TelegramError("У бота уже работает webhook или другой обработчик обновлений")
        if status == 429:
            raise TelegramError("Telegram ограничил частоту отправки. Повторите проверку позже")
        try:
            result = json.loads(body) if len(body) <= max_response_bytes else None
        except (ValueError, UnicodeError):
            result = None
        if not 200 <= status < 300 or not isinstance(result, dict) or result.get("ok") is not True:
            raise TelegramError(
                "Telegram не подтвердил отправку сообщения. "
                "Проверьте канал перед повторной попыткой"
            )
        return result.get("result")
