"""
Точечная проверка в общем журнале прогонов Tracker.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from services.errors import ConflictError, NotFoundError, ValidationError
from services.session_container import DEFAULT_SESSION_IMAGE, SESSION_IMAGE_ENV
from services.session_test_environment import SERVICES, connection_environment
from services.test_check_snapshot import create_frozen_command
from services.test_profile_types import (
    MAX_FAILURE_EXIT_CODE,
    MAX_TEST_TIMEOUT_SECONDS,
    MIN_FAILURE_EXIT_CODE,
    MIN_TEST_TIMEOUT_SECONDS,
    TestExecutionProfile,
    TestProfile,
)

MAX_COMMAND_LENGTH = 10_000


class CommandCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository_id: uuid.UUID
    command: str = Field(min_length=1, max_length=MAX_COMMAND_LENGTH)
    idempotency_key: uuid.UUID
    retry: bool = False
    gitlab_profile: Literal["unit_lint", "integration"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    check: str = Field(default="focused", pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    start_dependencies: bool = Field(default=False, strict=True)
    services: list[Literal["mysql", "postgres", "redis"]] = Field(default_factory=list)
    timeout_seconds: int | None = Field(
        default=None, strict=True, ge=MIN_TEST_TIMEOUT_SECONDS, le=MAX_TEST_TIMEOUT_SECONDS
    )
    failure_exit_codes: (
        list[Annotated[int, Field(strict=True, ge=MIN_FAILURE_EXIT_CODE, le=MAX_FAILURE_EXIT_CODE)]]
        | None
    ) = None

    @field_validator("command")
    @classmethod
    def nonempty_command(cls, value: str) -> str:
        if not value.strip() or "\0" in value:
            raise ValueError("Укажите непустую команду без нулевых символов")
        return value

    @field_validator("services")
    @classmethod
    def unique_services(cls, values: list[str]) -> list[str]:
        return sorted(set(values))

    @field_validator("failure_exit_codes")
    @classmethod
    def valid_failure_codes(cls, values: list[int] | None) -> list[int] | None:
        return sorted(set(values)) if values is not None else None


async def create_command_run(
    db: AsyncSession, *, task: Task, request: CommandCheckRequest, source: str = "agent"
) -> TestRun:
    fingerprint = request.model_dump(mode="json", exclude={"retry"})
    existing = await db.scalar(
        sa.select(TestRun).where(
            TestRun.task_id == task.id, TestRun.idempotency_key == request.idempotency_key
        )
    )
    if existing is not None:
        if existing.profile.get("command_request") != fingerprint:
            raise ConflictError("Ключ повторного запуска уже используется другой проверкой")
        return existing
    repository = await db.scalar(
        sa.select(Repository)
        .join(TaskRepository, TaskRepository.repository_id == Repository.id)
        .where(Repository.id == request.repository_id, TaskRepository.task_id == task.id)
    )
    if repository is None:
        raise NotFoundError("Репозиторий не привязан к задаче")
    profile = TestProfile.model_validate(repository.test_profile or {})
    configured = repository.test_profile is not None and profile.local_runner == "compose"
    if configured and request.services:
        raise ValidationError(
            "Для профиля репозитория сервисы задаются в Compose; используйте start_dependencies"
        )
    if not configured and request.start_dependencies:
        raise ValidationError(
            "Для общего образа перечислите необходимые сервисы в services вместо start_dependencies"
        )
    profile.commands[request.check] = request.command
    profile.start_dependencies[request.check] = (
        request.start_dependencies if configured else bool(request.services)
    )
    profile.failure_exit_codes[request.check] = (
        request.failure_exit_codes
        if request.failure_exit_codes is not None
        else profile.failure_exit_codes.get(request.check, [1])
    )
    if request.timeout_seconds is not None:
        profile.timeout_seconds = request.timeout_seconds
    if not configured:
        profile.environment = {**profile.environment, **connection_environment(request.services)}
    snapshot = TestExecutionProfile(
        **profile.model_dump(exclude={"services"}),
        runner_image=None
        if configured
        else os.environ.get(SESSION_IMAGE_ENV, DEFAULT_SESSION_IMAGE),
        services=request.services,
        command_request=fingerprint,
    )

    return await create_frozen_command(
        db=db,
        task=task,
        repository=repository,
        request=request,
        snapshot=snapshot,
        initiator=source,
    )


def session_check_config(profile: TestExecutionProfile, snapshot: Path) -> dict[str, Any]:
    """
    Только одноразовый снимок и явно выбранные тестовые БД, без доступов сессии.
    """
    workdir = "/workspace/repository"
    runner: dict[str, Any] = {
        "image": profile.runner_image,
        "entrypoint": [],
        "working_dir": workdir,
        "environment": {"HOME": "/tmp", "CI_PROJECT_DIR": workdir},
        "volumes": [{"type": "bind", "source": str(snapshot), "target": workdir}],
        "cap_drop": ["ALL"],
        "user": f"{os.getuid()}:{os.getgid()}",
        "depends_on": {},
    }
    config: dict[str, Any] = {"services": {profile.service: runner}}
    for name in profile.services:
        spec = SERVICES[name]
        runner["depends_on"][f"test-{name}"] = {"condition": "service_healthy"}
        config["services"][f"test-{name}"] = {
            "image": spec["image"],
            "environment": spec["environment"],
            "command": spec["command"],
            "tmpfs": [spec["tmpfs"]],
            "mem_limit": spec["memory"],
            "healthcheck": {
                "test": ["CMD", *spec["health"]],
                "interval": "2s",
                "timeout": "5s",
                "retries": 60,
            },
        }
    return config


async def create_profile_check(
    *,
    db: AsyncSession,
    task: Task,
    repository_id: uuid.UUID,
    check: str,
    idempotency_key: uuid.UUID,
    source: str = "agent",
) -> TestRun:
    existing = await db.scalar(
        sa.select(TestRun).where(
            TestRun.task_id == task.id, TestRun.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        if (
            (existing.provider != "tracker" and not (existing.remote or {}).get("original_check"))
            or existing.repository_id != repository_id
            or ((existing.remote or {}).get("original_check") or existing.check) != check
        ):
            raise ConflictError("Ключ повторного запуска уже используется другой проверкой")
        return existing  # Повтор запроса использует исходный снимок профиля, включая старые записи.
    repository = await db.scalar(
        sa.select(Repository)
        .join(TaskRepository, TaskRepository.repository_id == Repository.id)
        .where(Repository.id == repository_id, TaskRepository.task_id == task.id)
    )
    if repository is None:
        raise NotFoundError("Репозиторий не привязан к задаче")
    profile = TestProfile.model_validate(repository.test_profile or {})
    if check not in profile.commands:
        raise ValidationError("Проверка отсутствует в профиле репозитория")
    request = CommandCheckRequest(
        repository_id=repository_id,
        check=check,
        command=profile.commands[check],
        gitlab_profile="unit_lint"
        if check in {"unit", "lint", "unit_lint"}
        else "integration"
        if check == "integration"
        else None,
        idempotency_key=idempotency_key,
        start_dependencies=profile.local_runner == "compose"
        and profile.start_dependencies.get(check, check != "lint"),
        services=profile.services if profile.local_runner == "session" else [],
    )
    return await create_command_run(db, task=task, request=request, source=source)
