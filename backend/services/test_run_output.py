"""
Ограниченные представления журналов для моделей; исходный журнал не меняется.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

from db.models.test_runs import TestRun
from services.ci_log_files import open_log, redact
from services.errors import ValidationError
from services.test_attempts import attempt_number

MCP_RESPONSE_BYTES = 64 * 1024
LOG_PAGE_BYTES = 8192
SUMMARY_BYTES = 4096
RESULT_JSON_BYTES = 24 * 1024
LOG_HEAD_BYTES = 512
LOG_TAIL_BYTES = 4096
ERROR_EXCERPT_BYTES = 3072
ERROR_LINE_BYTES = 400
MAX_ERROR_LINES = 20
NAME_BYTES = 256
CHECK_BYTES = 128
ERROR_BYTES = 1024
SHORT_TEXT_BYTES = 512
MAX_REPORTS = 10
_ERROR_LINE = re.compile(r"error|failed|exception|assert|passed|skipped|timed out", re.I)


def clip(text: str, size: int) -> str:
    return text.encode("utf-8")[:size].decode("utf-8", errors="ignore")


def log_excerpt(logs: str) -> str:
    """
    Начало, диагностические строки и конец, а не только хвост traceback.
    """
    if len(logs.encode("utf-8")) <= LOG_PAGE_BYTES:
        return logs
    lines = [clip(line, ERROR_LINE_BYTES) for line in logs.splitlines() if _ERROR_LINE.search(line)]
    errors = clip("\n".join(lines[-MAX_ERROR_LINES:]), ERROR_EXCERPT_BYTES)
    tail = logs.encode("utf-8")[-LOG_TAIL_BYTES:].decode("utf-8", errors="ignore")
    return clip(logs, LOG_HEAD_BYTES) + "\n[…]\n" + errors + "\n[…]\n" + tail


def compact_remote(remote: dict[str, Any] | None) -> dict[str, Any] | None:
    """Статус и прогресс без объёмных jobs и traceback; детали доступны через API."""
    if not remote:
        return None
    jobs = remote.get("jobs", [])
    report = remote.get("report") or {}
    return {
        "pipeline_id": remote.get("pipeline_id"),
        "web_url": clip(remote.get("web_url", ""), SHORT_TEXT_BYTES),
        "ref": clip(remote.get("ref", ""), NAME_BYTES),
        "sha": clip(remote.get("sha", ""), CHECK_BYTES),
        "state": clip(remote.get("state", ""), CHECK_BYTES),
        "job_count": len(jobs),
        "preparation_job_count": len(remote.get("preparation_jobs", [])),
        "successful_jobs": sum(job.get("status") == "success" for job in jobs),
        "failed_jobs": sum(job.get("status") == "failed" for job in jobs),
        "running_jobs": sum(job.get("status") == "running" for job in jobs),
        "report": {
            key: report.get(key, 0)
            for key in (
                "total_count",
                "success_count",
                "failed_count",
                "error_count",
                "skipped_count",
            )
        }
        if report
        else None,
    }


def compact_result(run: TestRun) -> dict[str, Any]:
    environment = run.profile.get("environment", {})
    logs = redact(run.logs or "", environment)
    payload = {
        "id": str(run.id),
        "repository_id": str(run.repository_id),
        "repository_name": clip(run.repository_name, NAME_BYTES),
        "check": clip(run.check, CHECK_BYTES),
        "source": run.source,
        "provider": run.provider,
        "fallback_reason": clip(
            redact((run.remote or {}).get("fallback_reason") or "", environment), ERROR_BYTES
        )
        or None,
        "fallback_warning": clip(
            redact((run.remote or {}).get("fallback_warning") or "", environment), ERROR_BYTES
        )
        or None,
        "executor_switches": (run.remote or {}).get("executor_switches", 0),
        "original_check": (run.remote or {}).get("original_check"),
        "environment_source": "gitlab_ci"
        if run.provider == "gitlab"
        else "tracker_image"
        if run.profile.get("runner_image")
        else "repository_compose",
        "ci_equivalence": "native" if run.provider == "gitlab" else "not_verified",
        "revision": run.revision,
        "remote": compact_remote(run.remote),
        "attempt_count": len(run.attempts or []),
        "infrastructure_attempts": run.profile.get("infrastructure_attempts", []),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "status": run.status,
        "cleanup_status": run.cleanup_status,
        "exit_code": run.exit_code,
        "error": clip(redact(run.error or "", environment), ERROR_BYTES),
        "cleanup_error": clip(redact(run.cleanup_error or "", environment), SHORT_TEXT_BYTES),
        "termination_reason": run.termination_reason,
        "command": clip(
            redact(run.profile.get("commands", {}).get(run.check, ""), environment), ERROR_BYTES
        ),
        "summary": clip(
            redact(
                run.summary
                or (
                    f"{run.repository_name} · {run.check}: {run.status}; "
                    f"код завершения: {run.exit_code}. {run.error or ''}"
                ),
                environment,
            ),
            SUMMARY_BYTES,
        ),
        "summary_source": "model" if run.summary else "technical",
        "summary_error": clip(redact(run.summary_error or "", environment), SHORT_TEXT_BYTES),
        "logs": log_excerpt(logs),
        "logs_cleaned_at": run.logs_cleaned_at.isoformat() if run.logs_cleaned_at else None,
        "log_bytes": len(logs.encode("utf-8")),
        "log_bytes_scope": "database_tail",
        "logs_truncated": len(logs.encode("utf-8")) > LOG_PAGE_BYTES,
        "log_access": "read_check_log: run_id, offset=0, limit=8192, version=''",
        "log_artifact": run.log_artifact,
        "log_complete": bool(run.log_artifact),
        "report_files": [clip(path, NAME_BYTES) for path in (run.report_files or [])[:MAX_REPORTS]],
        "reports_truncated": len(run.report_files or []) > MAX_REPORTS,
        "reports_url": f"/api/tasks/{run.task_id}/test-runs/{run.id}",
    }
    # Учитываем экранирование JSON, а не только размер исходного текста.
    for key in ("logs", "summary", "command", "error", "cleanup_error"):
        while len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > RESULT_JSON_BYTES:
            value = payload[key]
            if not isinstance(value, str) or not value:
                break
            payload[key] = clip(value, len(value.encode("utf-8")) // 2)
            if key == "logs":
                payload["logs_truncated"] = True
    return payload


def log_page(
    run: TestRun, *, offset: str, limit: str, version: str, task_code: str | None = None
) -> dict[str, Any]:
    start, size = log_page_bounds(offset, limit)
    if run.log_artifact and task_code:
        try:
            with open_log(task_code, run.id, attempt=attempt_number(run)) as file:
                state = os.fstat(file.fileno())
                current = f"{state.st_ino}:{state.st_size}:{state.st_mtime_ns}"
                if version and version != current:
                    raise ValidationError("Журнал изменился; начните чтение с offset=0")
                if start > state.st_size:
                    raise ValidationError("offset выходит за пределы журнала")
                file.seek(start)
                data = file.read(size)
                if data and data[0] & 0xC0 == 0x80:
                    raise ValidationError("offset должен указывать на границу UTF-8")
                text = data.decode("utf-8", errors="ignore")
                if not text and start < state.st_size:
                    raise ValidationError("limit слишком мал для следующего символа UTF-8")
                after = os.fstat(file.fileno())
                if (state.st_size, state.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValidationError("Журнал изменился; начните чтение с offset=0")
                end = start + len(text.encode("utf-8"))
                return {
                    "id": str(run.id),
                    "logs": text,
                    "offset": start,
                    "next_offset": end,
                    "total_bytes": state.st_size,
                    "eof": end == state.st_size,
                    "version": current,
                    "log_complete": True,
                    "source": "artifact",
                }
        except OSError as exc:
            raise ValidationError("Полный журнал недоступен: удалён или ошибка хранения") from exc
    data = redact(run.logs or "", run.profile.get("environment", {})).encode("utf-8")
    current = hashlib.sha256(data).hexdigest()
    if version and version != current:
        raise ValidationError("Журнал изменился; начните чтение с offset=0 и version=''")
    if start > len(data) or (start < len(data) and data[start] & 0xC0 == 0x80):
        raise ValidationError("offset должен указывать на границу UTF-8 в журнале")
    text = data[start : start + size].decode("utf-8", errors="ignore")
    if not text and start < len(data):
        raise ValidationError("limit слишком мал для следующего символа UTF-8")
    end = start + len(text.encode("utf-8"))
    return {
        "id": str(run.id),
        "logs": text,
        "offset": start,
        "next_offset": end,
        "total_bytes": len(data),
        "eof": end == len(data),
        "version": current,
        "log_complete": False,
        "source": "database_tail",
    }


def log_page_bounds(offset: str, limit: str) -> tuple[int, int]:
    try:
        start, size = int(offset), int(limit)
    except (TypeError, ValueError) as exc:
        raise ValidationError("offset и limit должны быть целыми числами") from exc
    if start < 0 or not 1 <= size <= LOG_PAGE_BYTES:
        raise ValidationError("offset >= 0; limit от 1 до 8192 байт")
    return start, size
