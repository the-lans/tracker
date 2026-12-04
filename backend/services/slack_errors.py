"""
Общая классификация ошибок чтения Slack и ожидаемые права приложения.
"""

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
        "chat:write",
    }
)


def object_unavailable(exc: SlackError) -> bool:
    return exc.slack_code in OBJECT_UNAVAILABLE
