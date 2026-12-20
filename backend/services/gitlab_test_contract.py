"""
Явный контракт GitLab-проверок без распознавания названий через LLM.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from services.ci_log_files import redact

MAX_JOB_GROUP_SIZE = 50
MAX_JOB_NAME_LENGTH = 256
MAX_CONFIGURATION_VERSION_LENGTH = 128
DEFAULT_GITLAB_TIMEOUT_SECONDS = 7200
MIN_GITLAB_TIMEOUT_SECONDS = 60
MAX_GITLAB_TIMEOUT_SECONDS = 86400
MAX_REPORT_CASE_OUTPUT = 2000
MAX_REPORT_FAILURES = 10


class GitlabChecks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preparation: list[str] = Field(
        default_factory=lambda: ["build:test"], max_length=MAX_JOB_GROUP_SIZE
    )
    unit: list[str] = Field(default_factory=lambda: ["test:unit"], max_length=MAX_JOB_GROUP_SIZE)
    lint: list[str] = Field(default_factory=lambda: ["lint"], max_length=MAX_JOB_GROUP_SIZE)
    integration: list[str] = Field(
        default_factory=lambda: ["test:integration"], max_length=MAX_JOB_GROUP_SIZE
    )

    @model_validator(mode="after")
    def valid_names(self) -> GitlabChecks:
        names = self.preparation + self.unit + self.lint + self.integration
        if any(not name.strip() or len(name) > MAX_JOB_NAME_LENGTH for name in names):
            raise ValueError("Укажите непустые имена jobs длиной до 256 символов")
        for group in (self.preparation, self.unit, self.lint, self.integration):
            if len(set(group)) != len(group):
                raise ValueError("Имена jobs внутри группы не должны повторяться")
        return self

    def names(self, profile: str) -> list[str]:
        return list(
            dict.fromkeys(self.unit + self.lint if profile == "unit_lint" else self.integration)
        )


class GitlabTestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: int = Field(gt=0)
    configuration_version: str = Field(min_length=1, max_length=MAX_CONFIGURATION_VERSION_LENGTH)
    jobs: GitlabChecks = Field(default_factory=GitlabChecks)
    test_only_jobs: GitlabChecks = Field(default_factory=GitlabChecks)
    timeout_seconds: int = Field(
        default=DEFAULT_GITLAB_TIMEOUT_SECONDS,
        ge=MIN_GITLAB_TIMEOUT_SECONDS,
        le=MAX_GITLAB_TIMEOUT_SECONDS,
    )


class RemoteJob(BaseModel):
    id: int
    name: str
    status: str
    web_url: str = ""
    failure_reason: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    duration: float | None = None
    queued_duration: float | None = None
    coverage_failed: bool = False
    coverage_passed_count: int = 0


class RemoteCheck(BaseModel):
    _poll_started: float = PrivateAttr(default=0.0)

    configuration_version: str = ""
    fallback_reason: str | None = None
    executor_switches: int = 0
    original_check: str | None = None
    local_revision: str | None = None
    repository_url: str | None = None
    credential_id: str | None = None
    api_url: str | None = None
    stop_error: str | None = None
    version_pending: bool = False
    contract: Literal["repository", "test_only"] = "repository"
    requested_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    project_id: int
    ref: str
    sha: str
    profile: Literal["unit_lint", "integration"]
    pipeline_id: int | None = None
    owned: bool = False
    web_url: str = ""
    state: str = "discovering"
    jobs: list[RemoteJob] = Field(default_factory=list)
    preparation_jobs: list[RemoteJob] = Field(default_factory=list)
    report: dict[str, Any] | None = None
    warning: str | None = None
    post_started_at: str | None = None
    stop_started_at: str | None = None
    last_success_at: str | None = None
    poll_errors: int = 0
    api_errors: int = 0
    poll_count: int = 0
    last_poll_duration_seconds: float | None = None


TERMINAL_JOB_STATUSES = {"success", "failed", "canceled", "skipped"}
INFRA_FAILURES = {
    "runner_system_failure",
    "stuck_or_timeout_failure",
    "scheduler_failure",
    "api_failure",
    "data_integrity_failure",
    "runner_unsupported",
    "missing_dependency_failure",
    "job_execution_timeout",
    "archived_failure",
    "unmet_prerequisites",
}


def current_jobs(jobs: list[dict[str, Any]], names: list[str]) -> list[RemoteJob]:
    """
    GitLab API с include_retried=false; дубликаты имени означают части matrix.
    """
    return [RemoteJob.model_validate(job) for job in jobs if job.get("name") in names]


def jobs_result(jobs: list[RemoteJob], names: list[str]) -> str | None:
    if not names:
        return "check_error"
    if set(names) - {job.name for job in jobs}:
        return "check_error"
    if any(job.status not in TERMINAL_JOB_STATUSES for job in jobs):
        return None
    if any(job.failure_reason in INFRA_FAILURES for job in jobs):
        return "ci_error"
    if any(job.status == "failed" for job in jobs):
        return "failed"
    if any(job.status == "canceled" for job in jobs):
        return "cancelled"
    if any(job.status == "skipped" for job in jobs):
        return "check_error"
    return "passed"


def selected_report(
    report: dict[str, Any],
    jobs: list[RemoteJob],
    details: dict[str, Any] | None = None,
    *,
    environment: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """
    Pipeline JUnit может содержать отчёты других проверок: отбираем по job ID.
    """
    ids = {job.id for job in jobs}
    suites = [
        suite
        for suite in report.get("test_suites", [])
        if suite.get("build_ids") and set(suite["build_ids"]).issubset(ids)
    ]
    if not suites:
        return None
    keys = ("total_count", "success_count", "failed_count", "error_count", "skipped_count")
    result: dict[str, Any] = {key: sum(int(suite.get(key, 0)) for suite in suites) for key in keys}
    eligible_names = {suite.get("name") for suite in suites}
    result["failures"] = [
        {
            "name": redact(str(case.get("name", "")), environment or {})[:MAX_JOB_NAME_LENGTH],
            "status": case.get("status"),
            "system_output": redact(str(case.get("system_output", "")), environment or {})[
                :MAX_REPORT_CASE_OUTPUT
            ],
        }
        for suite in (details or {}).get("test_suites", [])
        if suite.get("name") in eligible_names
        for case in suite.get("test_cases", [])
        if case.get("status") in {"failed", "error"}
    ][:MAX_REPORT_FAILURES]
    return result


class CoverageOnlyResult(BaseModel):
    """
    Итог всей job, публикуемый CI, а не промежуточный текст pytest.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    result: Literal["coverage_only"]
    completed: Literal[True]
    passed: int = Field(gt=0)
    failed: Literal[0]
    errors: Literal[0]
