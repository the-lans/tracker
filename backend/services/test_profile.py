"""Определение настроек проверок по файлам репозитория."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml

from clients.gitlab import GitlabClient, project_path_from_git_url
from db.models.repositories import Repository
from services.errors import ValidationError
from services.git_credentials import gitlab_api_access
from services.git_ops import _deploy_key_env, _run_git
from services.gitlab_test_contract import GitlabChecks, GitlabTestConfig
from services.gitlab_test_detection import SCRIPT_FILES, detect_test_only_contract, script_exists
from services.repository_validation import validate_branch_name, validate_git_url
from services.test_profile_types import TestProfile

PROFILE_CLONE_TIMEOUT_SECONDS = 120
PROFILE_HTTP_TIMEOUT_SECONDS = 15
COMPOSE_FILENAMES = ("compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml")


async def gitlab_project_id(repository: Repository) -> int:
    validate_git_url(repository.git_url)
    access = gitlab_api_access(repository.git_credential)
    if access is None:
        raise ValidationError("Для определения Project ID включите GitLab API в учётных данных Git")
    async with httpx.AsyncClient(timeout=PROFILE_HTTP_TIMEOUT_SECONDS) as http_client:
        client = GitlabClient(base_url=access.base_url, token=access.token, http_client=http_client)
        project = await client.get_project(project_path_from_git_url(repository.git_url))
    identifier = project.get("id")
    if isinstance(identifier, bool) or not isinstance(identifier, int) or identifier <= 0:
        raise ValidationError("GitLab API не вернул действительный Project ID")
    return identifier


def detect_directory(root: Path) -> TestProfile:
    filenames = [name for name in COMPOSE_FILENAMES if (root / name).is_file()]
    if not filenames:
        commands = {
            check: f'CI_PROJECT_DIR="$PWD" sh scripts/{filename}'
            for check, filename in SCRIPT_FILES.items()
            if check != "integration" and script_exists(root, filename)
        }
        if commands:
            return TestProfile(local_runner="session", commands=commands)
        raise ValidationError("В корне репозитория не найден Compose-файл")
    try:
        data: Any = yaml.safe_load((root / filenames[0]).read_text()) or {}
    except yaml.YAMLError as exc:
        raise ValidationError("Compose-файл содержит ошибку YAML") from exc
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise ValidationError("Compose-файл должен содержать раздел services")
    services = data.get("services", {})
    preferred = ("app", "backend", "web", "api", "tests", "test", "runner")
    service = next((name for name in preferred if name in services), next(iter(services), None))
    if service is None:
        raise ValidationError("Compose-файл не содержит сервисов")
    commands = {}
    for name, file in (
        ("lint", "lint.sh"),
        ("unit", "unittests.sh"),
        ("integration", "integrationtests.sh"),
    ):
        if (root / "scripts" / file).is_file():
            commands[name] = f"sh /app/scripts/{file}"
    adapter = detect_pool_adapter(root)
    return TestProfile(
        compose_files=[filenames[0]], service=service, commands=commands, pool_adapter=adapter
    )


def detect_pool_adapter(root: Path) -> Literal["shop-service", "master-api", "generic"] | None:
    """Тот же файловый контракт для новых и ранее сохранённых профилей."""
    adapter: Literal["shop-service", "master-api", "generic"] | None = None
    if (root / "app/shop_service/settings.py").is_file():
        adapter = "shop-service"
    elif (root / "app/core/settings.py").is_file() and (
        root / "app/external/clients/redis_client.py"
    ).is_file():
        adapter = "master-api"
    return adapter


async def detect_remote(
    *,
    repository: Repository,
    branch: str,
    detect_gitlab: bool = False,
) -> TestProfile:
    validate_git_url(repository.git_url)
    validate_branch_name(branch)
    with tempfile.TemporaryDirectory(prefix="tracker-check-profile-") as temp:
        root = Path(temp)
        async with _deploy_key_env(repository) as environment:
            async with asyncio.timeout(PROFILE_CLONE_TIMEOUT_SECONDS):
                await _run_git(
                    "clone",
                    "--depth",
                    "1",
                    "--branch",
                    branch,
                    "--",
                    repository.git_url,
                    str(root / "source"),
                    cwd=root,
                    env=environment,
                )
        source = root / "source"
        contract = detect_test_only_contract(source) if detect_gitlab else None
        if contract and not any((source / name).is_file() for name in COMPOSE_FILENAMES):
            profile = TestProfile(
                local_runner="session",
                commands={
                    check: f'CI_PROJECT_DIR="$PWD" sh scripts/{filename}'
                    for check, filename in SCRIPT_FILES.items()
                    if check != "integration" and script_exists(source, filename)
                },
            )
        else:
            profile = detect_directory(source)
        if contract:
            profile.gitlab = GitlabTestConfig(
                project_id=await gitlab_project_id(repository),
                configuration_version=contract.configuration_version,
                jobs=GitlabChecks(preparation=[], unit=[], lint=[], integration=[]),
                test_only_jobs=contract.checks,
            )
        return profile
