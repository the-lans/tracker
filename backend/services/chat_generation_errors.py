"""Понятная причина отказа модели без секретов из ответа провайдера."""

from clients.agent_types import TurnResult
from services.activity_stream import safe_text

RETRY_DELAYS = (5, 15)
RETRYABLE_ERRORS = frozenset({"server_overloaded", "server_error"})
ERROR_DETAIL_CHARS = 2000


def generation_failure(result: TurnResult, *, secrets: tuple[str, ...]) -> str:
    code = result.assistant_error
    reason = {
        "server_overloaded": (
            "Выбранная модель перегружена. Попробуйте позже или выберите другую модель."
        ),
        "server_error": "Временный сбой сервиса модели. Попробуйте позже.",
        "invalid_request": "Модель отклонила запрос. Проверьте параметры и размер контекста.",
        "billing_error": "Провайдер отклонил запрос из-за оплаты аккаунта.",
    }.get(code or "", "Модель не смогла завершить ответ.")
    payload = result.result
    details = [reason]
    if code:
        details.append(f"Код: {code}.")
    if payload.api_error_status is not None:
        details.append(f"HTTP: {payload.api_error_status}.")
    if payload.result:
        details.append(f"Ответ провайдера: {payload.result}")
    if payload.errors:
        details.extend(payload.errors)
    # Маскируем до обрезки: граница не должна разрезать секрет.
    return safe_text("\n".join(details), secrets)[:ERROR_DETAIL_CHARS]
