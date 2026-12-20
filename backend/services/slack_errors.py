"""
Общая классификация ошибок чтения Slack и ожидаемые права приложения.
"""

from dataclasses import dataclass

from clients.slack import SlackError

OBJECT_UNAVAILABLE = frozenset(
    {
        "channel_not_found",
        "not_in_channel",
        "access_denied",
        "no_permission",
        "thread_not_found",
        "message_not_found",
    }
)
CONNECTION_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "account_inactive",
        "missing_scope",
    }
)
EXPECTED_SCOPES = frozenset(
    {
        "emoji:read",
        "reactions:read",
        "users:read",
        "channels:read",
        "groups:read",
        "channels:history",
        "groups:history",
        "im:history",
        "mpim:history",
        "im:read",
        "mpim:read",
        "search:read",
        "files:read",
        "files:write",
        "chat:write",
    }
)


def object_unavailable(exc: SlackError) -> bool:
    return exc.slack_code in OBJECT_UNAVAILABLE


@dataclass(frozen=True)
class SlackReadIssue:
    channel_id: str
    code: str | None
    thread_ts: str | None = None

    def describe(self) -> str:
        reasons = {
            "channel_not_found": "Диалог не найден или недоступен подключению",
            "thread_not_found": "Обсуждение не найдено или недоступно",
            "message_not_found": "Сообщение не найдено или недоступно",
            "not_in_channel": "Нет участия в канале",
            "access_denied": "Slack запретил доступ",
            "no_permission": "Slack запретил доступ",
        }
        thread = f" · тред {self.thread_ts}" if self.thread_ts else ""
        code = self.code or "unknown_error"
        reason = reasons.get(code, "Ошибка чтения Slack")
        return f"{self.channel_id}{thread}: {reason} ({code})"
