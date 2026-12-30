"""
Автоматическая очистка удаляет только подтверждённо опубликованные клоны.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from services.backup.selection import (
    GIT_SELECTION_TIMEOUT_SECONDS,
    BackupSelection,
    declared_cache,
)
from services.errors import ConflictError
from services.git_ops import _run_git, trusted_repository_env
from services.task_passes import remove_directory


async def remove_published_clones(db: AsyncSession, task: Task, root: Path) -> None:
    if root.is_symlink():
        raise ConflictError("Каталог задачи подменён ссылкой")
    repositories = (
        await db.scalars(
            sa.select(Repository)
            .join(TaskRepository, TaskRepository.repository_id == Repository.id)
            .where(TaskRepository.task_id == task.id)
        )
    ).all()
    known: set[str] = set()
    retained: list[str] = []
    for repository in repositories:
        directory = root / repository.name
        if repository.name in {".", ".."} or directory.parent != root or directory.is_symlink():
            retained.append(repository.name)
            continue
        known.add(repository.name)
        if not directory.exists():
            continue
        selection = BackupSelection(root=root, component="task_repos")
        try:
            async with (
                asyncio.timeout(GIT_SELECTION_TIMEOUT_SECONDS),
                trusted_repository_env(repository, directory) as (snapshot, env),
            ):
                prefix = ("--git-dir", str(snapshot.directory), "--work-tree", str(directory))
                _, output, _ = await _run_git(
                    *prefix,
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--ignored=matching",
                    cwd=snapshot.directory,
                    env=env,
                )
                for entry in output.split("\0"):
                    if not entry:
                        continue
                    if (
                        not entry.startswith("!! ")
                        or not selection.excludes_path(f"{repository.name}/{entry[3:]}".rstrip("/"))
                        or not declared_cache(directory / entry[3:].rstrip("/"))
                    ):
                        raise ConflictError("Есть локальные изменения или неизвестные файлы")
                # refs/remotes могут быть устаревшими: публикацию подтверждает Git-сервер.
                await _run_git(
                    "fetch",
                    "--prune",
                    "origin",
                    "+refs/heads/*:refs/remotes/origin/*",
                    cwd=snapshot.directory,
                    env=env,
                )
                _, unpublished, _ = await _run_git(
                    "rev-list",
                    "--max-count=1",
                    "HEAD",
                    "--all",
                    "--not",
                    "--remotes=origin",
                    cwd=snapshot.directory,
                    env=env,
                )
                if unpublished.strip():
                    raise ConflictError("Есть неопубликованные коммиты")
        except Exception:
            # Неопределённый результат проверки никогда не разрешает удаление клона.
            retained.append(repository.name)
            continue
        await remove_directory(directory)
    if root.is_dir() and not root.is_symlink():
        for child in root.iterdir():
            if child.name in known:
                continue
            # Неизвестные данные вне клонов сохраняются. Пустые каталоги не содержат работы.
            if child.is_dir() and not child.is_symlink() and not any(child.iterdir()):
                child.rmdir()
        if not any(root.iterdir()):
            root.rmdir()
    if retained:
        raise ConflictError(
            "Автоматическая очистка сохранила неопубликованные или недоступные клоны: "
            + ", ".join(retained)
        )
