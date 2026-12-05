"""
Понятные статусы из разрешённых служебных сообщений SDK, без сырых метаданных.
"""

from __future__ import annotations

import math
from typing import Any

MILLISECONDS_PER_SECOND = 1000
HTTP_STATUS_MIN = 100
HTTP_STATUS_MAX = 599
STATUS_LABELS = {
    "requesting": "Отправляю запрос к модели",
    "thinking": "Модель обрабатывает запрос",
    "compacting": "Сжимаю контекст сессии",
    "loading": "Подготавливаю запрос к модели",
}


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def activity_status(subtype: str, data: dict[str, Any]) -> str | None:
    if subtype == "init":
        return "Сессия модели подключена"
    if subtype == "status":
        value = data.get("status")
        return STATUS_LABELS.get(value) if isinstance(value, str) else None
    if subtype != "api_retry":
        return None
    attempt = _positive_int(data.get("attempt"))
    maximum = _positive_int(data.get("max_retries"))
    summary = "Повторяю запрос к модели"
    if attempt is not None:
        summary = f"Повтор {attempt}"
        if maximum is not None and maximum >= attempt:
            summary += f" из {maximum}"
        summary += ": запрос к модели"
    code = _positive_int(data.get("error_status"))
    if code is not None and HTTP_STATUS_MIN <= code <= HTTP_STATUS_MAX:
        summary += f" · ошибка API HTTP {code}"
    delay = _positive_int(data.get("retry_delay_ms"))
    if delay is not None:
        seconds = math.ceil(delay / MILLISECONDS_PER_SECOND)
        summary += f" · пауза перед повтором {seconds} с"
    return summary
