"""Зафиксированные копии кода для отдельного запроса чата."""

from __future__ import annotations

import asyncio
import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.repositories import Repository
from services.distributed_lock import wait_for_lock
from services.errors import ConflictError, ExternalServiceError
from services.git_ops import _credential_environment, _deploy_key_env, _run_git
from services.repository_validation import validate_branch_name, validate_repository_name
from services.task_workspace import resolve_repos_root

_GIT_TIMEOUT_SECONDS = 240
_LOCK_TTL_SECONDS = 600
_LOCK_WAIT_SECONDS = 300
logger = get_logger("chat_workspace")


@dataclass(frozen=True, slots=True)
class RepositorySnapshot:
    repository_id: uuid.UUID
    name: str
    commit: str


def project_root() -> Path:
    return resolve_repos_root() / "chat-project"


def snapshot_root(chat_id: uuid.UUID, run_id: uuid.UUID) -> Path:
    return project_root() / "snapshots" / str(chat_id) / str(run_id)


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


async def refresh_enabled_repositories(db: AsyncSession, redis: Redis) -> None:
    for repository in await enabled_repositories(db):
        try:
            async with _updated_cache(repository, redis):
                pass
        except (ExternalServiceError, ConflictError) as exc:
            logger.warning(
                "chat_repository_refresh_failed",
                repository_id=str(repository.id),
                error=exc.message,
            )


async def prepare_snapshot(
    db: AsyncSession, redis: Redis, *, chat_id: uuid.UUID, run_id: uuid.UUID
) -> list[RepositorySnapshot]:
    """Обновляет кеш и создаёт независимую копию каждого включённого репозитория.

    Снимок не содержит общих ссылок на объекты кеша: дальнейший fetch и
    обслуживание кеша не влияют на уже работающий запрос.
    """
    repositories = await enabled_repositories(db)
    target = snapshot_root(chat_id, run_id)
    target.mkdir(parents=True, exist_ok=False)
    result: list[RepositorySnapshot] = []
    try:
        for repository in repositories:
            name = validate_repository_name(repository.name)
            async with _updated_cache(repository, redis) as (cache, commit):
                local_env = _credential_environment()
                destination = target / name
                await _run_git(
                    "clone",
                    "--no-hardlinks",
                    "--no-checkout",
                    "--",
                    str(cache),
                    str(destination),
                    cwd=target,
                    env=local_env,
                )
                await _run_git("checkout", "--detach", commit, cwd=destination, env=local_env)
                result.append(RepositorySnapshot(repository.id, name, commit))
        return result
    except (Exception, asyncio.CancelledError):
        shutil.rmtree(target, ignore_errors=True)
        raise


def remove_snapshot(chat_id: uuid.UUID, run_id: uuid.UUID) -> None:
    path = snapshot_root(chat_id, run_id)
    if path.exists():
        shutil.rmtree(path)
