"""
Образы, необходимые следующему запуску нод, сессий и тестов.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.pipelines import Node
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from services.backup.verify import VERIFY_POSTGRES_IMAGE
from services.container_monitor import run_docker
from services.docker_mounts import mapped_mount_args
from services.git_ops import _deploy_key_env, _run_git
from services.nodes.script import DEFAULT_RUNNER_IMAGES
from services.repository_validation import validate_branch_name, validate_git_url
from services.session_container import DEFAULT_SESSION_IMAGE, SESSION_IMAGE_ENV
from services.session_test_environment import SERVICES
from services.task_workspace import resolve_repos_root, task_root
from services.test_profile_types import TestExecutionProfile, TestProfile
from services.test_runs import (
    ACTIVE_STATUSES,
    COMPOSE_RENDER_CPUS,
    COMPOSE_RENDER_IMAGE,
    COMPOSE_RENDER_MEMORY,
    inside,
    project_name,
    run_directory,
    snapshot_repository,
)

PROFILE_TIMEOUT_SECONDS = 180
PARSER_STOP_TIMEOUT_SECONDS = 10
MAX_MANIFEST_CHARS = 8 * 1024 * 1024
PROFILE_STAGING_DIRECTORY = ".docker-image-cleanup"
PROFILE_STAGING_PREFIX = "profile-"


async def profile_images(
    repository: Repository,
    *,
    profile: TestProfile | None = None,
    source_root: Path | None = None,
    branch: str | None = None,
) -> set[str]:
    """
    Тот же изолированный Compose-парсер, что у исполнителя тестов.

    Недоверенные include/env_file не получают доступ к файловой системе
    воркера. Никаких build/up/pull; ошибка запрещает удаление образов.
    """
    profile = profile or TestProfile.model_validate(repository.test_profile)
    if profile.local_runner == "session":
        return {os.environ.get(SESSION_IMAGE_ENV, DEFAULT_SESSION_IMAGE)}
    branch = branch or repository.default_branch
    validate_git_url(repository.git_url)
    validate_branch_name(branch)
    scratch = resolve_repos_root() / PROFILE_STAGING_DIRECTORY
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=PROFILE_STAGING_PREFIX, dir=scratch) as temporary:
        root = Path(temporary)
        source = (root / "source").resolve()
        async with asyncio.timeout(PROFILE_TIMEOUT_SECONDS):
            if source_root is None:
                # Авторизация остаётся вне монтируемого source, но внутри
                # каталога запуска: после SIGKILL её уберёт следующий проход.
                async with _deploy_key_env(repository, temporary_root=root) as environment:
                    await _run_git(
                        "clone",
                        "--depth",
                        "1",
                        "--branch",
                        branch,
                        "--",
                        repository.git_url,
                        str(source),
                        cwd=root,
                        env=environment,
                    )
            else:
                copying = asyncio.create_task(
                    asyncio.to_thread(snapshot_repository, source_root, source)
                )
                try:
                    await asyncio.shield(copying)
                except asyncio.CancelledError:
                    await copying
                    raise
            example = inside(source, ".env.example")
            env_file = source / ".env"
            if env_file.is_symlink():
                raise RuntimeError("Профиль тестирования содержит ссылку вместо .env")
            variables = "\n".join(
                key + "='" + value.replace("'", "\\'") + "'"
                for key, value in profile.environment.items()
            )
            env_file.write_text(
                (example.read_text() if example.is_file() else "") + "\n" + variables
            )
            env_file.chmod(0o600)
            return await render_snapshot_images(source, profile, project="tracker-cleanup-profile")


def _image_references(config: dict[str, Any], profile: TestProfile) -> set[str]:
    services = config.get("services")
    if not isinstance(services, dict) or profile.service not in services:
        raise RuntimeError("Manifest тестов не содержит сервис выполнения")
    images: set[str] = set()
    for service in services.values():
        if not isinstance(service, dict):
            raise RuntimeError("Некорректный сервис в manifest тестов")
        image = service.get("image")
        if image is not None:
            if not isinstance(image, str) or not image:
                raise RuntimeError("Некорректная ссылка на образ в manifest тестов")
            images.add(image)
    return images


async def render_snapshot_images(source: Path, profile: TestProfile, *, project: str) -> set[str]:
    """
    Только читает закреплённый снимок, не переписывает его .env и файлы.
    """
    source = source.resolve()
    env_file = inside(source, ".env")
    if not env_file.is_file():
        raise RuntimeError("Снимок тестового окружения ещё не готов")
    compose = ["docker", "compose", "--env-file", str(env_file), "--project-name", project]
    for filename in profile.compose_files:
        compose.extend(["--file", str(inside(source, filename))])
    compose.extend(["--profile", "*", "config", "--format", "json"])
    parser_name = f"tracker-image-profile-{uuid.uuid4().hex}"
    async with asyncio.timeout(PROFILE_TIMEOUT_SECONDS):
        try:
            config = json.loads(
                await run_docker(
                    "run",
                    "--name",
                    parser_name,
                    "--rm",
                    "--pull=never",
                    "--network=none",
                    f"--memory={COMPOSE_RENDER_MEMORY}",
                    f"--cpus={COMPOSE_RENDER_CPUS}",
                    *await mapped_mount_args(source, resolve_repos_root(), source, readonly=True),
                    "-w",
                    str(source),
                    COMPOSE_RENDER_IMAGE,
                    "timeout",
                    "-k",
                    str(PARSER_STOP_TIMEOUT_SECONDS),
                    str(PROFILE_TIMEOUT_SECONDS),
                    *compose,
                    check=True,
                )
            )
        except BaseException:
            async with asyncio.timeout(PARSER_STOP_TIMEOUT_SECONDS):
                await run_docker("rm", "--force", parser_name)
            raise
    return _image_references(config, profile)


def _read_manifest(path: Path) -> dict[str, Any]:
    with path.open() as stream:
        content = stream.read(MAX_MANIFEST_CHARS + 1)
    if len(content) > MAX_MANIFEST_CHARS:
        raise RuntimeError("Manifest тестов превышает допустимый размер")
    config = json.loads(content)
    if not isinstance(config, dict):
        raise RuntimeError("Некорректный manifest тестов")
    return config


def _purge_profile_staging() -> None:
    # Вызывается до создания новых копий и под блокировкой полного запуска.
    root = resolve_repos_root() / PROFILE_STAGING_DIRECTORY
    if root.is_symlink():
        raise RuntimeError("Каталог временных копий не должен быть символической ссылкой")
    if not root.exists():
        return
    for path in root.iterdir():
        if not path.name.startswith(("tmp", PROFILE_STAGING_PREFIX)):
            continue
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)


async def purge_profile_staging() -> None:
    await asyncio.to_thread(_purge_profile_staging)


async def protected_references(db: AsyncSession) -> set[str]:
    references = {
        *DEFAULT_RUNNER_IMAGES.values(),
        os.environ.get(SESSION_IMAGE_ENV, DEFAULT_SESSION_IMAGE),
        COMPOSE_RENDER_IMAGE,
        VERIFY_POSTGRES_IMAGE,
        *(spec["image"] for spec in SERVICES.values()),
    }
    references.update(
        image
        for image in (
            await db.scalars(sa.select(Node.docker_image).where(Node.docker_image.is_not(None)))
        ).all()
        if image is not None
    )
    repositories = (
        await db.scalars(sa.select(Repository).where(Repository.test_profile.is_not(None)))
    ).all()
    for repository in repositories:
        if repository.test_profile is None:
            continue
        try:
            references.update(await profile_images(repository))
        except Exception as exc:
            # Не включаем stdout Compose, URL Git или переменные профиля в лог.
            raise RuntimeError(
                f"Не удалось определить защищённые образы профиля {repository.id} "
                f"({type(exc).__name__})"
            ) from None
    # Снимок профиля уже запущенной проверки может отличаться от текущего
    # профиля репозитория и от Compose базовой ветки.
    runs = await db.execute(
        sa.select(TestRun, Task, Repository)
        .join(Task, Task.id == TestRun.task_id)
        .join(Repository, Repository.id == TestRun.repository_id)
        .where(TestRun.status.in_(ACTIVE_STATUSES), TestRun.provider == "tracker")
    )
    for run, task, repository in runs:
        source = task_root(resolve_repos_root(), task) / repository.name
        branch = await db.scalar(
            sa.select(TaskRepository.base_branch).where(
                TaskRepository.task_id == task.id,
                TaskRepository.repository_id == repository.id,
            )
        )
        try:
            execution = TestExecutionProfile.model_validate(run.profile)
            if execution.local_runner == "session":
                # Выполняется в защищённом session image, Compose-снимок не используется.
                continue
            if execution.runner_image:
                references.add(execution.runner_image)
                references.update(SERVICES[name]["image"] for name in execution.services)
                continue
            profile = TestProfile.model_validate(
                execution.model_dump(include=set(TestProfile.model_fields))
            )
            directory = run_directory(task, run.id)
            manifest = inside(directory, "compose.json")
            snapshot = inside(directory, "source")
            if not snapshot.is_dir() and (directory / "checkpoint.ready").is_file():
                snapshot = inside(directory, "checkpoint")
            if manifest.is_file():
                references.update(
                    _image_references(await asyncio.to_thread(_read_manifest, manifest), profile)
                )
            elif snapshot.is_dir():
                references.update(
                    await render_snapshot_images(snapshot, profile, project=project_name(run.id))
                )
            else:
                references.update(
                    await profile_images(
                        repository,
                        profile=profile,
                        source_root=source if (source / ".git").exists() else None,
                        branch=branch,
                    )
                )
        except Exception as exc:
            raise RuntimeError(
                f"Не удалось определить защищённые образы активной проверки {run.id} "
                f"({type(exc).__name__})"
            ) from None
    return references


async def active_run_projects(db: AsyncSession) -> set[str]:
    ids = await db.scalars(sa.select(TestRun.id).where(TestRun.status.in_(ACTIVE_STATUSES)))
    return {project_name(run_id) for run_id in ids}
