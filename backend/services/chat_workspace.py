"""Общие рабочие репозитории и шаблоны сессий чатов."""

from __future__ import annotations

import asyncio
import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.chats import Chat
from db.models.repositories import Repository, Template
from services.chat_paths import (
    project_root,
    repositories_directory,
    session_directory,
)
from services.chat_repository_lock import repository_files_lock
from services.distributed_lock import wait_for_lock
from services.errors import ConflictError, ExternalServiceError
from services.git_ops import _credential_environment, _deploy_key_env, _run_git
from services.repository_validation import validate_branch_name, validate_repository_name
from services.workspace_templates import load_repository_templates, write_template_files

_GIT_TIMEOUT_SECONDS = 240
_LOCK_TTL_SECONDS = 600
_LOCK_WAIT_SECONDS = 300
logger = get_logger("chat_workspace")


@dataclass(frozen=True, slots=True)
class RepositoryVersion:
    repository_id: uuid.UUID
    name: str
    commit: str


async def enabled_repositories(db: AsyncSession) -> list[Repository]:
    return list(
        (
            await db.scalars(
                sa.select(Repository)
                .where(Repository.available_for_chats.is_(True))
                .order_by(Repository.name, Repository.id)
            )
        ).all()
    )


@asynccontextmanager
async def _updated_cache(repository: Repository, redis: Redis) -> AsyncIterator[tuple[Path, str]]:
    name = validate_repository_name(repository.name)
    branch = validate_branch_name(repository.default_branch)
    reference = f"refs/heads/{branch}"
    cache_root = project_root() / "cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    cache = cache_root / f"{repository.id}.git"
    temp = cache_root / f".{repository.id}-{uuid.uuid4()}.tmp"
    try:
        async with wait_for_lock(
            redis,
            f"lock:chat-repository:{repository.id}",
            ttl_seconds=_LOCK_TTL_SECONDS,
            wait_seconds=_LOCK_WAIT_SECONDS,
        ) as locked:
            if not locked:
                raise ConflictError(f"Обновление репозитория {name} занято")
            async with asyncio.timeout(_GIT_TIMEOUT_SECONDS):
                async with _deploy_key_env(repository) as env:
                    if not cache.exists():
                        try:
                            await _run_git(
                                "clone",
                                "--bare",
                                "--single-branch",
                                "--branch",
                                branch,
                                "--",
                                repository.git_url,
                                str(temp),
                                cwd=cache_root,
                                env=env,
                            )
                            temp.rename(cache)
                        finally:
                            if temp.exists():
                                shutil.rmtree(temp)
                    else:
                        await _run_git(
                            "fetch",
                            "--no-tags",
                            "--force",
                            "--",
                            repository.git_url,
                            f"+{reference}:{reference}",
                            cwd=cache,
                            env=env,
                        )
                _, revision, _ = await _run_git(
                    "rev-parse",
                    "--verify",
                    f"{reference}^{{commit}}",
                    cwd=cache,
                    env=_credential_environment(),
                )
                yield cache, revision.strip()
    except ExternalServiceError as exc:
        raise ExternalServiceError(
            f"Репозиторий {name}: {exc.message}", is_transient=exc.is_transient
        ) from exc
    except TimeoutError as exc:
        raise ExternalServiceError(
            f"Репозиторий {name}: время обновления истекло", is_transient=True
        ) from exc


def repository_path(repository: Repository) -> Path:
    return repositories_directory() / validate_repository_name(repository.name)


async def _working_revision(repository: Repository) -> str | None:
    destination = repository_path(repository)
    if not destination.is_dir():
        return None
    if destination.is_symlink():
        raise ConflictError("Рабочий репозиторий не должен быть символьной ссылкой")
    env = _credential_environment()
    _, origin, _ = await _run_git("config", "--get", "remote.origin.url", cwd=destination, env=env)
    if origin.strip() != str(project_root() / "cache" / f"{repository.id}.git"):
        raise ConflictError(f"Рабочий каталог {repository.name} принадлежит другому репозиторию")
    _, revision, _ = await _run_git("rev-parse", "HEAD", cwd=destination, env=env)
    return revision.strip()


async def _refresh_repository(repository: Repository, redis: Redis, *, wait: bool = False) -> bool:
    async with _updated_cache(repository, redis) as (cache, commit):
        async with repository_files_lock(
            repository.id, exclusive=True, wait_seconds=_LOCK_WAIT_SECONDS if wait else 0
        ) as locked:
            if not locked:
                logger.info("chat_repository_update_deferred", repository_id=str(repository.id))
                return False
            destination = repository_path(repository)
            current = await _working_revision(repository)
            if current == commit:
                return True
            destination.parent.mkdir(parents=True, exist_ok=True)
            env = _credential_environment()
            if current is None:
                temporary = destination.parent / f".{repository.id}-{uuid.uuid4()}.tmp"
                try:
                    await _run_git(
                        "clone",
                        "--no-hardlinks",
                        "--no-checkout",
                        "--",
                        str(cache),
                        str(temporary),
                        cwd=destination.parent,
                        env=env,
                    )
                    await _run_git("checkout", "--detach", commit, cwd=temporary, env=env)
                    temporary.rename(destination)
                finally:
                    shutil.rmtree(temporary, ignore_errors=True)
            else:
                await _run_git(
                    "fetch", "--no-tags", "--", str(cache), commit, cwd=destination, env=env
                )
                await _run_git("checkout", "--detach", commit, cwd=destination, env=env)
            logger.info("chat_repository_updated", repository_id=str(repository.id), commit=commit)
            return True


def _restore_templates(chat_id: uuid.UUID, templates: list[Template]) -> None:
    target = session_directory(chat_id)
    target.mkdir(parents=True, exist_ok=True)
    for template in templates:
        written = write_template_files(target, template.files)
        if written:
            logger.info(
                "chat_template_files_written",
                chat_id=str(chat_id),
                template_id=str(template.id),
                files=written,
            )


async def refresh_enabled_repositories(db: AsyncSession, redis: Redis) -> None:
    """
    Обновляет общий код и восстанавливает шаблоны существующих неактивных сессий.
    """
    repositories = await enabled_repositories(db)
    for repository in repositories:
        try:
            await _refresh_repository(repository, redis)
        except (ExternalServiceError, ConflictError) as exc:
            logger.warning(
                "chat_repository_refresh_failed",
                repository_id=str(repository.id),
                error=exc.message,
            )
    templates = await load_repository_templates(db, repositories)
    if not templates:
        return
    chat_ids = list((await db.scalars(sa.select(Chat.id))).all())
    for chat_id in chat_ids:
        if not session_directory(chat_id).is_dir():
            continue
        chat = await db.scalar(
            sa.select(Chat)
            .where(
                Chat.id == chat_id,
                Chat.generation_status.not_in(("queued", "running", "awaiting_limit", "stopping")),
            )
            .with_for_update(skip_locked=True)
        )
        if chat is None:
            continue
        _restore_templates(chat_id, templates)
        await db.commit()


@asynccontextmanager
async def prepare_chat_workspace(
    db: AsyncSession, redis: Redis, *, chat_id: uuid.UUID
) -> AsyncIterator[list[RepositoryVersion]]:
    """
    Готовит отсутствующий код, восстанавливает шаблоны и удерживает общее чтение.
    """
    started = asyncio.get_running_loop().time()
    repositories = await enabled_repositories(db)
    for repository in repositories:
        if not repository_path(repository).is_dir():
            if not await _refresh_repository(repository, redis, wait=True):
                raise ConflictError("Подготовка общего репозитория занята")
    async with AsyncExitStack() as locks:
        for repository in sorted(repositories, key=lambda item: item.id):
            locked = await locks.enter_async_context(
                repository_files_lock(
                    repository.id,
                    exclusive=False,
                    wait_seconds=_LOCK_WAIT_SECONDS,
                )
            )
            if not locked:
                raise ConflictError("Общие репозитории обновляются; повторите запрос")
        result = []
        for repository in repositories:
            commit = await _working_revision(repository)
            if commit is None:
                raise ConflictError(f"Репозиторий {repository.name} не подготовлен")
            result.append(RepositoryVersion(repository.id, repository.name, commit))
        _restore_templates(chat_id, await load_repository_templates(db, repositories))
        logger.info(
            "chat_workspace_ready",
            chat_id=str(chat_id),
            repositories=len(result),
            duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
        )
        yield result
