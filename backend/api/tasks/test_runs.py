"""
Ручной запуск, история и очистка проверок задачи.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from api.dependencies import get_current_user
from api.schemas.test_runs import StartTestRunRequest, TestRunResponse
from api.tasks.common import get_task_or_404
from db.models.test_runs import TestRun
from db.models.users import User
from db.session import get_session
from services.errors import ConflictError, NotFoundError
from services.gitlab_test_logs import log_chunks, open_remote_log
from services.gitlab_test_runs import create_gitlab_run, retry_remote
from services.maintenance import work_admission
from services.test_command_checks import (
    CommandCheckRequest,
    create_command_run,
    create_profile_check,
)
from services.test_dispatch import dispatch_test
from services.test_runs import ACTIVE_STATUSES, LOCAL_FAILURE_STATUSES
from tasks.test_runs import cleanup_test_run

router = APIRouter(prefix="/tasks", tags=["tasks"])
Db = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]


async def owned_run(db: AsyncSession, task_id: uuid.UUID, run_id: uuid.UUID) -> TestRun:
    run = await db.get(TestRun, run_id)
    if run is None or run.task_id != task_id:
        raise NotFoundError("Прогон не найден")
    return run


@router.post("/{task_id}/test-runs", response_model=TestRunResponse, status_code=201)
async def start_test_run(
    task_id: uuid.UUID,
    body: StartTestRunRequest,
    db_session: Db,
    current_user: CurrentUser,
) -> TestRun:
    task = await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        create = create_gitlab_run if body.scope == "full" else create_profile_check
        run = await create(
            db=db_session,
            task=task,
            repository_id=body.repository_id,
            check=body.check,
            source="manual",
            idempotency_key=body.idempotency_key,
        )
        dispatch_test(run)
        return run


@router.get("/{task_id}/test-runs", response_model=list[TestRunResponse])
async def list_test_runs(
    task_id: uuid.UUID,
    db_session: Db,
    current_user: CurrentUser,
) -> list[dict[str, Any]]:
    await get_task_or_404(db_session, task_id, current_user)
    columns = [getattr(TestRun, field) for field in TestRunResponse.model_fields if field != "logs"]
    rows = await db_session.execute(
        sa.select(*columns)
        .where(
            TestRun.task_id == task_id,
        )
        .order_by(TestRun.created_at.desc(), TestRun.id.desc())
        .limit(100)
    )
    result = [dict(row) for row in rows.mappings()]
    for row in result:
        if row["resource_usage"]:
            for container in row["resource_usage"].get("containers", []):
                container["logs"] = None
    return result


@router.get("/{task_id}/test-runs/{run_id}", response_model=TestRunResponse)
async def get_test_run(
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    db_session: Db,
    current_user: CurrentUser,
) -> TestRun:
    await get_task_or_404(db_session, task_id, current_user)
    return await owned_run(db_session, task_id, run_id)


@router.post("/{task_id}/test-runs/{run_id}/stop", response_model=TestRunResponse)
async def stop_test_run(
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    db_session: Db,
    current_user: CurrentUser,
) -> TestRun:
    await get_task_or_404(db_session, task_id, current_user)
    run = await owned_run(db_session, task_id, run_id)
    if run.status in ACTIVE_STATUSES or (
        run.provider == "tracker" and run.status in LOCAL_FAILURE_STATUSES
    ):
        run.cancel_requested = True
        await db_session.commit()
        dispatch_test(run)
    return run


@router.post("/{task_id}/test-runs/{run_id}/cleanup", status_code=202)
async def retry_test_cleanup(
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    db_session: Db,
    current_user: CurrentUser,
) -> None:
    await get_task_or_404(db_session, task_id, current_user)
    run = await owned_run(db_session, task_id, run_id)
    if run.status in ACTIVE_STATUSES:
        raise ConflictError("Сначала остановите выполняющийся прогон")
    if run.provider != "gitlab":
        cleanup_test_run.delay(str(run.id))


@router.post("/{task_id}/test-runs/{run_id}/retry", response_model=TestRunResponse)
async def retry_test_run(
    task_id: uuid.UUID, run_id: uuid.UUID, db_session: Db, current_user: CurrentUser
) -> TestRun:
    await get_task_or_404(db_session, task_id, current_user)
    run = await owned_run(db_session, task_id, run_id)
    async with work_admission():
        if run.provider == "gitlab":
            return await retry_remote(db_session, run)

        if not run.profile.get("command_request"):
            raise ConflictError(
                "Для старого прогона повторите команду через инструмент точечных проверок"
            )
        task = await get_task_or_404(db_session, task_id, current_user)
        request = CommandCheckRequest.model_validate(
            {**run.profile["command_request"], "idempotency_key": uuid.uuid4(), "retry": True}
        )
        repeated = await create_command_run(db_session, task=task, request=request)
        dispatch_test(repeated)
        return repeated


@router.get(
    "/{task_id}/test-runs/{run_id}/gitlab/jobs/{job_id}/log",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/plain": {"schema": {"type": "string", "format": "binary"}}}}
    },
)
async def gitlab_job_log(
    task_id: uuid.UUID, run_id: uuid.UUID, job_id: int, db_session: Db, current_user: CurrentUser
) -> Any:
    await get_task_or_404(db_session, task_id, current_user)
    run = await owned_run(db_session, task_id, run_id)
    if run.provider != "gitlab":
        raise NotFoundError("Удалённая проверка не найдена")
    file = await open_remote_log(db_session, run, job_id)
    return StreamingResponse(
        content=log_chunks(file),
        background=BackgroundTask(file.close),
        media_type="text/plain",
        headers={"Content-Disposition": f'attachment; filename="gitlab-job-{job_id}.log"'},
    )
