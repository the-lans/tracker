"""
Временные и постоянные сбои Claude Agent SDK (раздел 17.3 ТЗ).

Временный сбой стоит повторить по retry-политике ноды (раздел 11.7);
постоянный повтором не лечится — нода сразу падает, задача уходит в
`failed`, автор получает уведомление. Сбои GitLab API классифицирует сам
клиент (`clients/gitlab.py`, `ExternalServiceError.is_transient`).
"""

from __future__ import annotations

from claude_agent_sdk import ClaudeSDKError, CLINotFoundError, ResultMessage

from clients.agent_types import AgentError

# `AssistantMessage.error` (claude_agent_sdk.types.AssistantMessageError):
# неверный логин, неоплаченный аккаунт и отклонённый запрос не исправятся
# повтором; `rate_limit`, `server_error` и `unknown` — временные.
AUTHENTICATION_FAILED = "authentication_failed"
PROXY_UNAVAILABLE_STATUS = 503

PERMANENT_ASSISTANT_ERRORS = frozenset(
    {AUTHENTICATION_FAILED, "billing_error", "invalid_request"},
)


def normalize_assistant_error(error: str | None, result: ResultMessage) -> str | None:
    # Прокси оборачивает постоянный отказ OAuth в HTTP 503; это не временный сбой API.
    message = (result.result or "").lower()
    proxy_unavailable = result.api_error_status == PROXY_UNAVAILABLE_STATUS or (
        result.api_error_status is None
        and message.startswith(f"api error: {PROXY_UNAVAILABLE_STATUS}")
    )
    if result.is_error and proxy_unavailable:
        if "auth_unavailable" in message and "account_on_hold" in message:
            return AUTHENTICATION_FAILED
    return error


def is_transient_assistant_error(assistant_error: str | None) -> bool:
    return assistant_error not in PERMANENT_ASSISTANT_ERRORS


def is_transient_sdk_exception(exc: ClaudeSDKError | AgentError) -> bool:
    """
    Не найденный CLI — ошибка установки, повтор бесполезен. Остальные
    исключения SDK (упавший процесс CLI, обрыв соединения, ошибка разбора
    потока) — временные: после переподключения сессии ход можно повторить.
    """
    if isinstance(exc, AgentError):
        return exc.failure.retryable
    return not isinstance(exc, CLINotFoundError)
