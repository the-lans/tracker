"""Доверенный pytest-плагин: ошибка остаётся в журнале до итоговой сводки."""

import json
import sys
from typing import Any

PREFIX = "TRACKER_PYTEST_FAILURE "
SUMMARY_PREFIX = "TRACKER_PYTEST_SUMMARY "
START_PREFIX = "TRACKER_PYTEST_START "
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


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: Any) -> None:
    """
    Передать результат тестов и предупреждение о пороге покрытия отдельно.
    """
    if _is_worker:
        return
    stats = terminalreporter.stats
    message = {
        "passed": len(stats.get("passed", [])),
        "failed": len(stats.get("failed", [])),
        "errors": len(stats.get("error", [])),
        "coverage_failed": _coverage_failed(config),
    }
    sys.stderr.write("\n" + SUMMARY_PREFIX + json.dumps(message) + "\n")
    sys.stderr.flush()


def pytest_sessionstart(session: Any) -> None:
    if not _is_worker:
        sys.stderr.write("\n" + START_PREFIX + "{}\n")
        sys.stderr.flush()


def _coverage_failed(config: Any) -> bool:
    cov = config.pluginmanager.getplugin("_cov")
    total = getattr(cov, "cov_total", None)
    threshold = getattr(getattr(cov, "options", None), "cov_fail_under", None)
    return (
        isinstance(total, (int, float))
        and isinstance(threshold, (int, float))
        and total < threshold
    )


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    """
    В Tracker порог покрытия — предупреждение, ошибки тестов сохраняют свой код.
    """
    cov = session.config.pluginmanager.getplugin("_cov")
    if (
        not _is_worker
        and exitstatus == 1
        and session.exitstatus == 1
        and session.testsfailed == 1
        and getattr(cov, "failed", None) is False
        and _coverage_failed(session.config)
    ):
        session.exitstatus = 0
