"""
Рабочая директория задачи: подготовка перед сессией и push по завершении.

ТЗ разделы: 1.2 (сценарии 1, 10), 3.1 (`task_repositories`, `templates`),
11.3 (слэш-команды из `.claude/commands/` шаблона), 17.4 (пуш в Git — под
распределённой блокировкой).

Структура: ``{repos_root}/{task.code}/`` — корень задачи и `cwd` сессии
Claude Code; внутри — по директории на каждый репозиторий. Файлы шаблона
(CLAUDE.md, .claude/commands/*.md, .claude/settings.json) пишутся в корень
задачи, а не внутрь git-репозиториев: Claude Code находит их из своего
`cwd`, и они не попадают в коммиты рабочих веток.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import sqlalchemy as sa

from app_logging.app_logs import write_app_log
from app_logging.config import get_logger
from db.models.enums import AppLogLevel, MergeStatus, RepositoryRole
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.users import User
from prompts.agent import (
    ADDED_REPOSITORIES_HEADER,
    ADDED_REPOSITORY_LINE,
    ADDED_REPOSITORY_READ_ONLY,
    ADDED_REPOSITORY_READ_WRITE,
)
from services.distributed_lock import acquire_task_operation_lock
from services.errors import ExternalServiceError
from services.git_ops import (
    GIT_IDENTITY_EMAIL,
    GIT_IDENTITY_NAME,
    clone_task_repository,
    configure_git_identity,
    push_task_repository,
)
from services.task_codes import validate_task_code
from services.workspace_templates import load_repository_templates, write_template_files

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("task_workspace")

GIT_PUSH_LOCK_OPERATION = "git_push"
GIT_PUSH_LOCK_TTL_SECONDS = 600
_GIT_PUSH_SHUTDOWN_GRACE_SECONDS = 30
_CLONE_LOG_SOURCE = "task_workspace"
# Роль репозитория в служебном сообщении агенту (раздел 3.2).
_ROLE_NOTICE = {
    RepositoryRole.READ_ONLY: ADDED_REPOSITORY_READ_ONLY,
    RepositoryRole.READ_WRITE: ADDED_REPOSITORY_READ_WRITE,
}


_REPOS_ROOT_ENV_VAR = "TRACKER_REPOS_ROOT"
_DEFAULT_REPOS_ROOT = "tracker/repos"


def resolve_repos_root() -> Path:
    """Корень репозиториев задач — volume `task_repos` (раздел 20.4)."""
    return Path(os.environ.get(_REPOS_ROOT_ENV_VAR, _DEFAULT_REPOS_ROOT))


def task_root(repos_root: Path, task: Task) -> Path:
    """
    Каталог задачи — прямой потомок корня: код проверяется и здесь (раздел 3.1).
    """
    return repos_root / validate_task_code(task.code)


def task_repos_path(task: Task) -> str:
    """
    `{{task.repos_path}}` (раздел 5): абсолютный путь директории репозиториев
    задачи на сервере — та же директория, с которой работают git и
    script-ноды, с завершающим "/".
    """
    return f"{task_root(resolve_repos_root(), task).resolve()}/"


def build_branch_name(task_code: str) -> str:
    """Рабочая ветка репозитория задачи — ``feature/RR-XXXXX`` (раздел 3.1)."""
    return f"feature/{task_code}"


async def load_task_repositories(
    db_session: AsyncSession,
    task_id: uuid.UUID,
) -> list[tuple[TaskRepository, Repository]]:
    # Флаг ребейза и статус слияния пишут периодические задачи в своих
    # сессиях БД; без перечитывания долгоживущая сессия воркера (`expire_on_commit`
    # выключен) видела бы значения на момент первой загрузки.
    stmt = (
        sa.select(TaskRepository, Repository)
        .join(Repository, Repository.id == TaskRepository.repository_id)
        .where(TaskRepository.task_id == task_id)
        .order_by(Repository.name)
        .execution_options(populate_existing=True)
    )
    return [(row[0], row[1]) for row in (await db_session.execute(stmt)).all()]


async def clone_missing_repositories(
    db_session: AsyncSession,
    *,
    task: Task,
    repos_root: Path,
    tolerate_errors: bool = False,
) -> list[tuple[TaskRepository, Repository]]:
    """
    Клонирует репозитории задачи, которых ещё нет в её каталоге, отмечает
    `cloned_at` и раскладывает файлы их шаблонов (существующие не трогает).

    Вызывается перед прогоном и между нодами: репозиторий можно добавить к
    задаче и во время работы (раздел 3.2). Возвращает склонированные впервые —
    повторный клон после очистки каталога (раздел 14.3) новым не считается.
    ``tolerate_errors`` — между нодами: сбой клона пишется в журнал, прогон
    идёт дальше, а клон повторится в следующей точке.
    """
    root = task_root(repos_root, task)
    root.mkdir(parents=True, exist_ok=True)
    cloned: list[tuple[TaskRepository, Repository]] = []
    first_cloned: list[tuple[TaskRepository, Repository]] = []
    owner = await db_session.get(User, task.created_by, populate_existing=True)
    name = owner.git_user_name if owner and owner.git_user_name else GIT_IDENTITY_NAME
    email = owner.git_user_email if owner and owner.git_user_email else GIT_IDENTITY_EMAIL
    for task_repository, repository in await load_task_repositories(db_session, task.id):
        if (root / repository.name / ".git").exists():
            await configure_git_identity(repo_dir=root / repository.name, name=name, email=email)
            if task_repository.cloned_at is None:
                # Привязку удаляли без удаления файлов и затем добавили снова.
                # Сохраняем рабочее дерево, а новую базу применим между ходами.
                task_repository.cloned_at = datetime.now(UTC)
                task_repository.rebase_requested_at = datetime.now(UTC)
                await db_session.commit()
                first_cloned.append((task_repository, repository))
                cloned.append((task_repository, repository))
            continue
        try:
            await clone_task_repository(
                repository=repository,
                task_repository=task_repository,
                task_code=task.code,
                repos_root=repos_root,
            )
        except ExternalServiceError as exc:
            if not tolerate_errors:
                raise
            await _log_clone_failure(task=task, repository=repository, error=exc)
            continue
        await configure_git_identity(repo_dir=root / repository.name, name=name, email=email)
        cloned.append((task_repository, repository))
        if task_repository.cloned_at is None:
            task_repository.cloned_at = datetime.now(UTC)
            await db_session.commit()
            first_cloned.append((task_repository, repository))
    await _write_templates(
        db_session,
        task=task,
        root=root,
        repositories=[repo for _, repo in cloned],
    )
    return first_cloned


async def _log_clone_failure(
    *,
    task: Task,
    repository: Repository,
    error: ExternalServiceError,
) -> None:
    logger.warning(
        "repository_clone_failed",
        task_id=str(task.id),
        repository_id=str(repository.id),
        error=str(error),
    )
    await write_app_log(
        level=AppLogLevel.ERROR,
        source=_CLONE_LOG_SOURCE,
        message=f"Не удалось склонировать добавленный репозиторий {repository.name}: {error}",
        context={"repository_id": str(repository.id)},
        task_id=task.id,
    )


async def _write_templates(
    db_session: AsyncSession,
    *,
    task: Task,
    root: Path,
    repositories: list[Repository],
) -> None:
    for template in await load_repository_templates(db_session, repositories):
        written = write_template_files(root, template.files)
        if written:
            logger.info(
                "template_files_written",
                task_id=str(task.id),
                template_id=str(template.id),
                files=written,
            )


def added_repositories_notice(
    root: Path,
    cloned: list[tuple[TaskRepository, Repository]],
) -> str | None:
    """Служебная строка для агента о репозиториях, добавленных по ходу задачи."""
    if not cloned:
        return None
    lines = [
        ADDED_REPOSITORY_LINE.format(
            name=repository.name,
            role=_ROLE_NOTICE[task_repository.role],
            path=root / repository.name,
        )
        for task_repository, repository in cloned
    ]
    return "\n".join([ADDED_REPOSITORIES_HEADER, *lines])


async def prepare_task_workspace(
    db_session: AsyncSession,
    *,
    task: Task,
    repos_root: Path,
) -> Path:
    """
    Клонирует ещё не склонированные репозитории и раскладывает файлы шаблонов.

    Идемпотентна: уже склонированный репозиторий (есть ``.git``) повторно не
    клонируется — так перезапуск после сбоя продолжает работу в той же
    рабочей ветке. Возвращает корень задачи (`cwd` сессии).
    """
    root = task_root(repos_root, task)
    await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
    pairs = await load_task_repositories(db_session, task.id)
    await _write_templates(
        db_session,
        task=task,
        root=root,
        repositories=[repo for _, repo in pairs],
    )

    if task.repo_cleaned_at is not None:
        # Директория снова на месте (перезапуск после очистки) — напоминание
        # об очистке (`cleanup_stale_worktrees`) снова должно её учитывать.
        task.repo_cleaned_at = None
        await db_session.commit()

    logger.info("task_workspace_prepared", task_id=str(task.id), repositories=len(pairs))
    return root


async def push_task_workspace(
    db_session: AsyncSession,
    *,
    task: Task,
    repos_root: Path,
    redis_client: Redis,
) -> None:
    """
    Раздел 1.2 (сценарий 10): пушит рабочие ветки read-write репозиториев.

    Под распределённой блокировкой (раздел 17.4, правило 12 CLAUDE.md):
    повторный запуск Celery-задачи не выполнит пуш параллельно.
    """
    root = task_root(repos_root, task)
    async with (
        acquire_task_operation_lock(
            redis_client,
            task_id=task.id,
            operation=GIT_PUSH_LOCK_OPERATION,
            ttl_seconds=GIT_PUSH_LOCK_TTL_SECONDS,
        ),
        asyncio.timeout(GIT_PUSH_LOCK_TTL_SECONDS - _GIT_PUSH_SHUTDOWN_GRACE_SECONDS),
    ):
        for task_repository, repository in await load_task_repositories(db_session, task.id):
            if task_repository.role is not RepositoryRole.READ_WRITE:
                continue
            await push_task_repository(
                repository=repository,
                task_repository=task_repository,
                repo_dir=root / repository.name,
            )
            task_repository.pushed_at = datetime.now(UTC)
            if task_repository.merge_status is MergeStatus.NOT_PUSHED:
                task_repository.merge_status = MergeStatus.PUSHED
            await db_session.commit()
