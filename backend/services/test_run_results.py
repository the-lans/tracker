"""
Подтверждённый итог попытки и прогресс её служебного завершения.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

ACTIVE_RUN_STATUSES = ("queued", "awaiting_limit", "agent", "preparing", "running", "retrying")

FINALIZATION_TIMEOUT_SECONDS = 300
MIN_FINALIZATION_TIMEOUT_SECONDS = 30
MAX_FINALIZATION_TIMEOUT_SECONDS = 1800
RESULT_ERROR_CHARS = 4000
RESULT_WRITE_ATTEMPTS = 3
RESULT_WRITE_RETRY_DELAY_SECONDS = 0.5
FINALIZATION_WARNING_TTL_SECONDS = 1800


class PytestSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    passed: int = Field(ge=0)
    failed: int = Field(ge=0)
    errors: int = Field(ge=0)
    coverage_failed: bool

    @property
    def tests_passed(self) -> bool:
        return self.passed > 0 and self.failed == 0 and self.errors == 0


class ExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_started_at: AwareDatetime
    completed_at: AwareDatetime
    status: Literal[
        "passed", "failed", "cancelled", "timed_out", "ci_error", "check_error", "retrying"
    ]
    exit_code: int | None = None
    command_started: bool
    pytest_summary: PytestSummary | None = None
    termination_reason: str | None = None
    error: str | None = Field(default=None, max_length=RESULT_ERROR_CHARS)
    phase: Literal["diagnostics", "reports", "cleanup", "done"] = "diagnostics"
    deadline_at: AwareDatetime | None = None
    finalization_error: str | None = Field(default=None, max_length=RESULT_ERROR_CHARS)
