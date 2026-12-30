"""
Общая история и сброс попытки, независимо от исполнителя.
"""

from db.models.test_runs import TestRun
from services.errors import ConflictError

MAX_SAVED_ATTEMPTS = 50


def restart_attempt(run: TestRun) -> None:
    if len(run.attempts or []) >= MAX_SAVED_ATTEMPTS:
        raise ConflictError("Достигнут предел 50 сохранённых попыток проверки")
    if run.cleanup_status != "done":
        raise ConflictError("Дождитесь подтверждённого завершения предыдущей попытки")
    remote = run.remote or {}
    run.attempts = [
        *(run.attempts or []),
        {
            "status": run.status,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "remote": {
                "web_url": remote.get("web_url"),
                "pipeline_id": remote.get("pipeline_id"),
                "sha": remote.get("sha"),
            },
            "error": run.error,
            "exit_code": run.exit_code,
            "log_artifact": run.log_artifact,
            "report_files": run.report_files,
            "execution_result": run.execution_result,
        },
    ]
    if run.remote:
        run.remote = {
            key: value
            for key, value in run.remote.items()
            if key
            not in {
                "fallback_pending",
                "fallback_blocked",
                "fallback_preflight_attempts",
                "fallback_warning",
                "fallback_original_status",
            }
        }
    run.status = "queued"
    run.cancel_requested = False
    run.started_at = run.finished_at = run.next_attempt_at = run.heartbeat_at = None
    run.execution_result = None
    run.resource_usage = None
    run.logs = ""
    run.logs_cleaned_at = None
    run.log_artifact = None
    run.report_files = []
    run.error = run.exit_code = run.summary = run.summary_error = run.termination_reason = None
    run.cleanup_error = None


def attempt_number(run: TestRun) -> int:
    """
    Первый запуск сохраняет прежние пути артефактов.
    """
    return len(run.attempts or []) + 1


def report_directory(run: TestRun) -> str:
    prefix = f"test-runs/{run.id}"
    number = attempt_number(run)
    return prefix if number == 1 else f"{prefix}/attempt-{number}"
