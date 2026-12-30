"""Профиль Compose и результаты проверок задачи."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from services.ci_log_files import redact
from services.test_profile_types import TestProfile as TestProfile
from services.test_run_metrics import RunResources
from services.test_run_results import ExecutionResult


class DetectProfileRequest(BaseModel):
    git_url: str
    git_credential_id: uuid.UUID | None = None
    branch: str = "master"
    detect_gitlab: bool = Field(default=False, strict=True)


class StartTestRunRequest(BaseModel):
    repository_id: uuid.UUID
    scope: Literal["targeted", "full"] = "targeted"
    check: str = Field(min_length=1)
    idempotency_key: uuid.UUID = Field(default_factory=uuid.uuid4)


class TestRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    task_id: uuid.UUID
    repository_id: uuid.UUID
    check: str
    profile: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def command(self) -> str:
        return redact(
            self.profile.get("commands", {}).get(self.check, ""),
            self.profile.get("environment", {}),
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def infrastructure_attempts(self) -> list[dict[str, Any]]:
        return list(self.profile.get("infrastructure_attempts", []))

    provider: str = "tracker"
    revision: str | None = None
    remote: dict[str, Any] | None = None
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    source: str
    status: str
    cancel_requested: bool = False
    cleanup_status: str
    cleanup_error: str | None
    exit_code: int | None
    resource_usage: RunResources | None = None
    execution_result: ExecutionResult | None = None
    logs: str = ""
    logs_cleaned_at: datetime | None = None
    error: str | None
    log_artifact: str | None = None
    summary: str | None = None
    summary_error: str | None = None
    termination_reason: str | None = None
    report_files: list[str]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    next_attempt_at: datetime | None = None
