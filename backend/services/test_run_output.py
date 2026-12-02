"""Ограниченные представления журналов для моделей; исходный журнал не меняется."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from db.models.test_runs import TestRun
from services.errors import ValidationError
from services.test_runs import redact

MCP_RESPONSE_BYTES = 64 * 1024
LOG_PAGE_BYTES = 8192
SUMMARY_BYTES = 4096
_ERROR_LINE = re.compile(r"error|failed|exception|assert|passed|skipped|timed out", re.I)


def clip(text: str, size: int) -> str:
    return text.encode("utf-8")[:size].decode("utf-8", errors="ignore")


def log_excerpt(logs: str) -> str:
    """Начало, диагностические строки и конец, а не только хвост traceback."""
    if len(logs.encode("utf-8")) <= 8192:
        return logs
    lines = [clip(line, 400) for line in logs.splitlines() if _ERROR_LINE.search(line)]
    errors = clip("\n".join(lines[-20:]), 3072)
    tail = logs.encode("utf-8")[-4096:].decode("utf-8", errors="ignore")
    return clip(logs, 512) + "\n[…]\n" + errors + "\n[…]\n" + tail


def compact_result(run: TestRun) -> dict[str, Any]:
    environment = run.profile.get("environment", {})
    logs = redact(run.logs or "", environment)
    payload = {
        "id": str(run.id),
        "repository_id": str(run.repository_id),
        "repository_name": clip(run.repository_name, 256),
        "check": clip(run.check, 128),
        "source": run.source,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "status": run.status,
        "cleanup_status": run.cleanup_status,
        "exit_code": run.exit_code,
        "error": clip(redact(run.error or "", environment), 1024),
        "cleanup_error": clip(redact(run.cleanup_error or "", environment), 512),
        "termination_reason": run.termination_reason,
        "command": clip(
            redact(run.profile.get("commands", {}).get(run.check, ""), environment), 1024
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
        "summary_error": clip(redact(run.summary_error or "", environment), 512),
        "logs": log_excerpt(logs),
        "log_bytes": len(logs.encode("utf-8")),
        "logs_truncated": len(logs.encode("utf-8")) > 8192,
        "log_access": "read_check_log: run_id, offset=0, limit=8192, version=''",
        "report_files": [clip(path, 256) for path in (run.report_files or [])[:10]],
        "reports_truncated": len(run.report_files or []) > 10,
        "reports_url": f"/api/tasks/{run.task_id}/test-runs/{run.id}",
    }
    # Учитываем экранирование JSON, а не только размер исходного текста.
    for key in ("logs", "summary", "command", "error", "cleanup_error"):
        while len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 24 * 1024:
            value = payload[key]
            if not isinstance(value, str) or not value:
                break
            payload[key] = clip(value, len(value.encode("utf-8")) // 2)
            if key == "logs":
                payload["logs_truncated"] = True
    return payload


def log_page(run: TestRun, *, offset: str, limit: str, version: str) -> dict[str, Any]:
    try:
        start, size = int(offset), int(limit)
    except (TypeError, ValueError) as exc:
        raise ValidationError("offset и limit должны быть целыми числами") from exc
    if start < 0 or not 1 <= size <= LOG_PAGE_BYTES:
        raise ValidationError("offset >= 0; limit от 1 до 8192 байт")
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
    }
