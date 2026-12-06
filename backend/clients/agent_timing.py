"""
Часы ожидания пользователя, общие для исполнителей.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class UserWaitClock:
    """
    Раздел 7.3: таймаут ноды ограничивает ожидание ответа LLM, а не решения
    пользователя — время, пока ход ждёт ответа в виджете выбора (9.6), в него
    не входит. Не входит и служебный ход сжатия контекста (раздел 19.7): у
    него свой предел `COMPACT_TIMEOUT_SECONDS`.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._waited = 0.0
        self._started: float | None = None

    def begin(self) -> None:
        if self._started is None:
            self._started = self._now()

    def end(self) -> None:
        if self._started is not None:
            self._waited += self._now() - self._started
            self._started = None

    def is_waiting(self) -> bool:
        return self._started is not None

    def waited_seconds(self) -> float:
        """
        Сколько всего ход ждал пользователя, включая идущее сейчас ожидание.
        """
        current = self._now() - self._started if self._started is not None else 0.0
        return self._waited + current
