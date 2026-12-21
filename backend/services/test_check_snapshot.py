"""
Замораживание рабочей копии до очереди и дедупликация по её содержимому.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services.errors import ConflictError
from services.task_workspace import task_repos_path
from services.test_attempts import restart_attempt
from services.test_identity import check_identity, snapshot_identity
from services.test_profile_types import TestExecutionProfile
from services.test_run_lock import execution_lock
from services.test_run_results import ACTIVE_RUN_STATUSES

if TYPE_CHECKING:
    from services.test_command_checks import CommandCheckRequest


async def create_frozen_command(
    *,
    db: AsyncSession,
    task: Task,
    repository: Repository,
    request: CommandCheckRequest,
    snapshot: TestExecutionProfile,
    initiator: str = "agent",
) -> TestRun:
    # Цикл: test_runs -> test_command_checks -> test_check_snapshot.
    from services.test_runs import RUN_DIRECTORY, create_run, run_directory

    source = Path(task_repos_path(task)) / repository.name
    # До первого клонирования нет достоверного снимка: не используем ложный ключ HEAD.
    if not (source / ".git").exists():
        return await create_run(
            db=db,
            task=task,
            repository_id=request.repository_id,
            check=request.check,
            source=initiator,
            idempotency_key=request.idempotency_key,
            profile_snapshot=snapshot.model_dump(),
        )
    root = Path(task_repos_path(task)) / RUN_DIRECTORY
    root.mkdir(parents=True, exist_ok=True)
    await db.commit()  # Копирование и хеширование не удерживают транзакцию БД.
    temporary = Path(tempfile.mkdtemp(prefix="snapshot-", dir=root))
    try:
        checkpoint = temporary / "checkpoint"
        copying = asyncio.create_task(asyncio.to_thread(freeze_snapshot, source, checkpoint))
        try:
            revision = await asyncio.shield(copying)
        except asyncio.CancelledError:
            await copying
            raise
        parameters = request.model_dump(mode="json", exclude={"idempotency_key", "retry"})
        identity = check_identity(
            repository.id, revision, parameters, snapshot.model_dump(exclude={"command_request"})
        )
        run = await create_run(
            db=db,
            task=task,
            repository_id=request.repository_id,
            check=request.check,
            source=initiator,
            idempotency_key=request.idempotency_key,
            profile_snapshot=snapshot.model_dump(),
            identity=identity,
            revision=revision,
            commit=False,
        )
        with execution_lock(run.id) as owned:
            # Повтор и исполнитель используют одно владение. Identity map сессии
            # могла сохранить состояние до завершения другой транзакции.
            if not owned:
                await db.refresh(run)
                if run.status in ACTIVE_RUN_STATUSES:
                    await db.commit()
                    return run
                raise ConflictError("Предыдущая попытка ещё выполняется или завершает очистку")
            run = (
                await db.execute(
                    sa.select(TestRun)
                    .where(TestRun.id == run.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            if request.retry and run.status not in ACTIVE_RUN_STATUSES:
                restart_attempt(run)
                run.cleanup_status = "pending"
            directory = run_directory(task, run.id)
            if not (directory / "checkpoint.ready").exists() and run.status == "queued":
                directory.mkdir(parents=True, exist_ok=True)
                if (directory / "checkpoint").exists():
                    raise ConflictError(
                        "Остался незавершённый снимок проверки; сначала выполните очистку"
                    )
                checkpoint.rename(directory / "checkpoint")
                (directory / "checkpoint.ready").touch()
            await db.commit()
        return run
    finally:
        cleanup = asyncio.create_task(
            asyncio.to_thread(shutil.rmtree, temporary, ignore_errors=True, onerror=None)
        )
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise


def freeze_snapshot(source: Path, checkpoint: Path) -> str:
    from services.test_runs import snapshot_repository

    snapshot_repository(source, checkpoint)
    return snapshot_identity(checkpoint)
