"""Доверенный pytest-плагин: ошибка остаётся в журнале до итоговой сводки."""

import json
import sys
from typing import Any

PREFIX = "TRACKER_PYTEST_FAILURE "
MAX_TRACE = 6000
_is_worker = False


def pytest_runtest_logreport(report: Any) -> None:
    # Контроллер xdist получает тот же report; процессы-воркеры не дублируют его.
    if not report.failed or _is_worker:
        return
    message = {
        "nodeid": str(report.nodeid)[:1000],
        "when": str(report.when)[:20],
        "traceback": str(report.longrepr)[:MAX_TRACE],
    }
    sys.stderr.write("\n" + PREFIX + json.dumps(message, ensure_ascii=True) + "\n")
    sys.stderr.flush()


def pytest_configure(config: Any) -> None:
    global _is_worker
    _is_worker = hasattr(config, "workerinput")
