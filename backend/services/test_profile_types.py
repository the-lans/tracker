"""
Контракт тестового окружения, общий для API и исполнителя.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from services.gitlab_test_contract import GitlabTestConfig
from services.test_run_results import (
    FINALIZATION_TIMEOUT_SECONDS,
    MAX_FINALIZATION_TIMEOUT_SECONDS,
    MIN_FINALIZATION_TIMEOUT_SECONDS,
)

DEFAULT_TEST_TIMEOUT_SECONDS = 900
MIN_TEST_TIMEOUT_SECONDS = 10
MAX_TEST_TIMEOUT_SECONDS = 7200
MIN_FAILURE_EXIT_CODE = 1
MAX_FAILURE_EXIT_CODE = 124
MAX_REQUIRED_ENVIRONMENT_NAMES = 100
MAX_FREE_DISK_MB = 1_048_576
MAX_FREE_INODES = 1_000_000_000
_CHECK_NAME_PATTERN = r"[a-z][a-z0-9_-]{0,63}"


class TestProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gitlab: GitlabTestConfig | None = None
    full_runner: Literal["auto", "gitlab", "local"] = Field(
        default="auto", exclude_if=lambda value: value == "auto"
    )
    local_runner: Literal["compose", "session"] = Field(
        default="compose", exclude_if=lambda value: value == "compose"
    )

    compose_files: list[str] = Field(default_factory=lambda: ["compose.yml"], min_length=1)
    service: str = Field(default="app", min_length=1)
    working_directory: str | None = None
    commands: dict[str, str] = Field(default_factory=dict)
    start_dependencies: dict[str, bool] = Field(default_factory=dict)
    failure_exit_codes: dict[str, list[int]] = Field(default_factory=dict)
    environment: dict[str, str] = Field(default_factory=dict)
    services: list[Literal["mysql", "postgres", "redis"]] = Field(default_factory=list)
    shared_services: bool = True
    timeout_seconds: int = Field(
        default=DEFAULT_TEST_TIMEOUT_SECONDS,
        ge=MIN_TEST_TIMEOUT_SECONDS,
        le=MAX_TEST_TIMEOUT_SECONDS,
    )
    preparation_timeout_seconds: int | None = Field(
        default=None, ge=MIN_TEST_TIMEOUT_SECONDS, le=MAX_TEST_TIMEOUT_SECONDS
    )
    finalization_timeout_seconds: int = Field(
        default=FINALIZATION_TIMEOUT_SECONDS,
        ge=MIN_FINALIZATION_TIMEOUT_SECONDS,
        le=MAX_FINALIZATION_TIMEOUT_SECONDS,
    )
    required_environment: list[str] = Field(
        default_factory=list, max_length=MAX_REQUIRED_ENVIRONMENT_NAMES
    )
    min_free_disk_mb: int = Field(default=0, ge=0, le=MAX_FREE_DISK_MB)
    min_free_inodes: int = Field(default=0, ge=0, le=MAX_FREE_INODES)
    report_paths: list[str] = Field(default_factory=list)
    memory_reservation_mb: int = Field(default=256, ge=128, le=1048576)

    @model_validator(mode="before")
    @classmethod
    def read_legacy_settings(cls, value: Any) -> Any:
        # Старые JSON-профили читаются без изменения команд и подключений.
        # Compose больше не переводится в общий пул по имени репозитория.
        if isinstance(value, dict):
            value = dict(value)
            value.pop("pool_adapter", None)
        return value

    @property
    def total_timeout_seconds(self) -> int:
        return (
            self.timeout_seconds
            + (self.preparation_timeout_seconds or self.timeout_seconds)
            + self.finalization_timeout_seconds
        )

    @field_validator("compose_files", "report_paths")
    @classmethod
    def relative_paths(cls, paths: list[str]) -> list[str]:
        for value in paths:
            path = PurePosixPath(value)
            if not value or path.is_absolute() or ".." in path.parts:
                raise ValueError("Укажите относительный путь внутри репозитория")
        return paths

    @field_validator("services")
    @classmethod
    def unique_services(cls, services: list[str]) -> list[str]:
        return sorted(set(services))

    @field_validator("commands")
    @classmethod
    def command_names(cls, commands: dict[str, str]) -> dict[str, str]:
        for name, command in commands.items():
            if not re.fullmatch(_CHECK_NAME_PATTERN, name) or not command.strip():
                raise ValueError("Укажите имя проверки латиницей и непустую команду")
        return commands

    @field_validator("failure_exit_codes")
    @classmethod
    def valid_failure_codes(cls, codes: dict[str, list[int]]) -> dict[str, list[int]]:
        for name, values in codes.items():
            if not re.fullmatch(_CHECK_NAME_PATTERN, name):
                raise ValueError("Укажите допустимое имя проверки")
            if any(code < MIN_FAILURE_EXIT_CODE or code > MAX_FAILURE_EXIT_CODE for code in values):
                raise ValueError("Коды провала проверки должны быть от 1 до 124")
        return codes

    @field_validator("required_environment")
    @classmethod
    def required_names(cls, names: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in names):
            raise ValueError("Укажите допустимое имя обязательной переменной")
        return list(dict.fromkeys(names))

    @field_validator("environment")
    @classmethod
    def environment_names(cls, environment: dict[str, str]) -> dict[str, str]:
        for name, value in environment.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "\0" in value:
                raise ValueError("Укажите допустимое имя и значение переменной окружения")
        return environment


class TestExecutionProfile(TestProfile):
    """
    Внутренний снимок запуска; настройки репозитория не изменяются.
    """

    ci_agent_execution_requested: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    memory_history: dict[str, Any] = Field(default_factory=dict)
    runner_image: str | None = None
    command_request: dict[str, Any] | None = None
    local_commands: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    infrastructure_attempts: list[dict[str, Any]] = Field(default_factory=list)
    test_environment_cleaned: bool = False
    infrastructure_retry_pending: bool = False
