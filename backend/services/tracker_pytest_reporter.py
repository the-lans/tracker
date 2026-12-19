"""
Доверенный pytest-плагин: ошибка остаётся в журнале до итоговой сводки.
"""

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

PREFIX = "TRACKER_PYTEST_FAILURE "
SUMMARY_PREFIX = "TRACKER_PYTEST_SUMMARY "
START_PREFIX = "TRACKER_PYTEST_START "
MAX_TRACE = 6000
MAX_NODE_ID_LENGTH = 1000
MAX_PHASE_LENGTH = 20
MAX_CI_SESSIONS = 1000
CI_RESULT_DIRECTORY = ".tracker-pytest-results"
CI_RESULT_ARTIFACT = "tracker-test-result.json"
CI_CONTRACT_ARTIFACT = "tracker-test-contract.json"

_is_worker = False
_result_file: Path | None = None


def pytest_runtest_logreport(report: Any) -> None:
    # Контроллер xdist получает тот же report; процессы-воркеры не дублируют его.
    if not report.failed or _is_worker:
        return
    message = {
        "nodeid": str(report.nodeid)[:MAX_NODE_ID_LENGTH],
        "when": str(report.when)[:MAX_PHASE_LENGTH],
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
    if _result_file is not None:
        _result_file.write_text(
            json.dumps(
                {
                    **message,
                    "completed": exitstatus in (0, 1),
                }
            )
        )
    sys.stderr.write("\n" + SUMMARY_PREFIX + json.dumps(message) + "\n")
    sys.stderr.flush()


def pytest_sessionstart(session: Any) -> None:
    global _result_file
    _result_file = None
    if not _is_worker:
        directory = os.environ.get("TRACKER_PYTEST_RESULT_DIR")
        if directory:
            root = Path(directory)
            root.mkdir(parents=True, exist_ok=True)
            _result_file = root / f"{uuid.uuid4().hex}.json"
            _result_file.write_text(json.dumps({"completed": False}))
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


def finalize_ci_contract(root: Path, configuration_version: str, job_status: str) -> None:
    """
    Итог всего job: позднее падение команды нельзя скрыть результатом pytest.
    """
    result = root / CI_RESULT_ARTIFACT
    result.unlink(missing_ok=True)
    (root / CI_CONTRACT_ARTIFACT).write_text(
        json.dumps(
            {
                "version": 1,
                "configuration_version": configuration_version,
            }
        )
    )
    records = sorted((root / CI_RESULT_DIRECTORY).glob("*.json"))
    if job_status != "success" or not records or len(records) > MAX_CI_SESSIONS:
        return
    try:
        values = [json.loads(path.read_text()) for path in records]
    except (OSError, ValueError):
        return
    if not all(isinstance(value, dict) and value.get("completed") is True for value in values):
        return
    if any(value.get("failed") != 0 or value.get("errors") != 0 for value in values):
        return
    passed = sum(value.get("passed", 0) for value in values)
    if passed <= 0 or not any(value.get("coverage_failed") is True for value in values):
        return
    result.write_text(
        json.dumps(
            {
                "version": 1,
                "result": "coverage_only",
                "completed": True,
                "passed": passed,
                "failed": 0,
                "errors": 0,
            }
        )
    )


if __name__ == "__main__":
    finalize_ci_contract(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
