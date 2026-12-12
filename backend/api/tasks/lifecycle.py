"""
Жизненный цикл задачи: пайплайн, запуск, перезапуск, возврат в новые,
очистка, пауза/продолжение/остановка, мост и отмена (раздел 13, 14 ТЗ).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.status import HTTP_202_ACCEPTED

from api.dependencies import get_current_user
from api.schemas import BindPipelineRequest, TaskResponse, TaskStatusChangeRequest
from api.tasks.common import TASKS_PREFIX, TASKS_TAGS, get_task_or_404, require_status
from db.models.enums import TaskStatus
from db.models.tasks import Task
from db.models.users import User
from db.session import get_session
from services.access import get_pipeline_for_user
from services.errors import ConflictError, ValidationError
from services.integrity import ensure_pipeline_attachable
from services.limit_wait import pause_limit_wait, stop_limit_wait
from services.maintenance import work_admission
from services.manual_admission import (
    ensure_manual_requests_drained,
    has_active_manual_request,
    lock_manual_task,
)
from services.redis_connection import redis_connection
from services.refining_chat import CHAT_BUSY_MESSAGE
from services.remote_control import start_bridge_reconnect
from services.session_context import clear_task_session_context
from services.task_cleanup import cleanup_task_repositories
from services.task_control import TaskControlCommand, request_task_control
from services.task_launch import ensure_task_launchable
from services.task_nodes import bind_pipeline_to_task
from services.task_queue import cancel_target_status, change_task_status_manually
from services.task_status import (
    PRE_LAUNCH_STATUSES,
    can_restore_paused_session,
    reset_task_run,
    transition_task_status,
)
from services.task_workspace import resolve_repos_root
from services.test_runs import cancel_task_runs
from tasks.celery_app import wake_task_dispatcher
from tasks.session_worker import continue_failed_task, restore_paused_task, run_task_session

router = APIRouter(prefix=TASKS_PREFIX, tags=TASKS_TAGS)


@router.post("/{task_id}/pipeline", response_model=TaskResponse)
async def bind_pipeline(
    task_id: uuid.UUID,
    body: BindPipelineRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """Раздел 3.1, правило 10 CLAUDE.md: создание `task_nodes` и обновление
    `tasks.pipeline_id` — атомарно, в одной транзакции."""
    task = await get_task_or_404(db_session, task_id, current_user)
    pipeline = await get_pipeline_for_user(db_session, body.pipeline_id, user=current_user)
    ensure_pipeline_attachable(pipeline)
    await bind_pipeline_to_task(
        db_session,
        task=task,
        pipeline_id=body.pipeline_id,
        disabled_node_ids=(
            set(body.disabled_node_ids) if body.disabled_node_ids is not None else None
        ),
    )
    # `updated_at` — колонка с `onupdate=sa.func.now()` (не `server_default`):
    # значение, вычисленное сервером при UPDATE, не возвращается автоматически
    # через RETURNING для обычного ORM-flush'а (в отличие от INSERT) — без
    # явного refresh атрибут остаётся "expired", и синхронная сериализация
    # Pydantic-ответа падает с `MissingGreenlet` при попытке лениво его подгрузить.
    await db_session.refresh(task)
    return task


@router.post("/{task_id}/start", response_model=TaskResponse)
async def start_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """
    Раздел 14.1, 14.4: «Выполнить» — из любого статуса до запуска сразу в
    `queued`, мимо очереди и лимита слотов; Celery-таск, владеющий сессией,
    подхватывает задачу асинхронно (`tasks/session_worker.py`).
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    if task.status not in PRE_LAUNCH_STATUSES:
        raise ConflictError("Выполнить можно только задачу, которая ещё не запущена")
    if task.chat_active:
        raise ConflictError(CHAT_BUSY_MESSAGE)
    await ensure_task_launchable(db_session, task)
    updated = await transition_task_status(
        db_session=db_session,
        task_id=task_id,
        from_status=task.status,
        to_status=TaskStatus.QUEUED,
        extra_values={"launched_manually": True, "queued_from_status": task.status},
    )

    run_task_session.delay(str(task_id))
    return updated


@router.post("/{task_id}/restart", response_model=TaskResponse)
async def restart_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """Раздел 14.2: «Перезапустить с текущей ноды» — упавшая нода выполняется
    заново, предшествующие ей — нет. Сессия продолжается по сохранённому
    `session_id` (раздел 6.1)."""
    task = await get_task_or_404(db_session, task_id, current_user)
    if task.status is not TaskStatus.FAILED or task.last_failed_order_index is None:
        raise ValidationError("Перезапуск доступен только для задачи в статусе failed")
    await ensure_task_launchable(db_session, task)
    run_task_session.delay(
        str(task_id),
        start_after_order_index=task.last_failed_order_index - 1,
    )
    await db_session.refresh(task)
    return task


@router.post("/{task_id}/continue-after-failure", status_code=HTTP_202_ACCEPTED)
async def continue_after_failure(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    task = await get_task_or_404(db_session, task_id, current_user)
    require_status(task, frozenset({TaskStatus.FAILED}), "Продолжить дальше можно после ошибки")
    await ensure_task_launchable(db_session, task)
    failure_at = task.finished_at.isoformat() if task.finished_at is not None else None
    continue_failed_task.delay(str(task_id), failure_at)


@router.post("/{task_id}/reset", response_model=TaskResponse)
async def reset_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """
    Раздел 14.2 «Вернуть в новые»: из `failed`/`done` — чтобы сменить пайплайн.
    """
    await get_task_or_404(db_session, task_id, current_user)
    updated = await reset_task_run(db_session, task_id=task_id)
    await db_session.refresh(updated)
    wake_task_dispatcher()
    return updated


@router.post("/{task_id}/status", response_model=TaskResponse)
async def change_task_status(
    task_id: uuid.UUID,
    body: TaskStatusChangeRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """
    Раздел 14.1: пользователь сам переводит задачу между статусами до запуска,
    а завершённую или упавшую — в архив или в статус до запуска со сбросом прогона.
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    previous = task.status
    async with redis_connection() as redis_client:
        updated = await change_task_status_manually(
            db_session,
            redis_client,
            task=task,
            to_status=body.to_status,
        )
    await db_session.refresh(updated)
    # Встала в очередь, ушла из неё или вернулась из `failed`/`done` (слот
    # освободился) — воркер очереди не ждёт расписания.
    if previous is not updated.status:
        wake_task_dispatcher()
    return updated


@router.post("/{task_id}/cleanup-repositories", response_model=TaskResponse)
async def cleanup_repositories(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """
    Раздел 14.3: удаление рабочей директории репозиториев — только вручную
    и только в `done`/`failed`; пользовательские файлы не затрагиваются.
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    await cleanup_task_repositories(db_session, task=task, repos_root=resolve_repos_root())
    await db_session.refresh(task)
    return task


@router.post("/{task_id}/clear-context", response_model=TaskResponse)
async def clear_context(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """
    Раздел 14.2: «очистить контекст» в `failed` — перезапуск начнёт новую сессию.
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    await clear_task_session_context(db_session, task=task)
    await db_session.refresh(task)
    return task


async def _send_task_control(task_id: uuid.UUID, command: TaskControlCommand) -> None:
    async with redis_connection() as redis_client:
        await request_task_control(redis_client, task_id, command)


@router.post("/{task_id}/pause", status_code=202)
async def pause_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Раздел 14.2 «Приостановить»: текущая нода дорабатывает, следующая
    не начинается — статус `paused` выставит воркер, владеющий сессией. У
    задачи в ожидании лимита воркера нет: после сброса она встанет на паузу."""
    task = await get_task_or_404(db_session, task_id, current_user)
    require_status(
        task,
        frozenset({TaskStatus.IN_PROGRESS, TaskStatus.AWAITING_LIMIT}),
        "Приостановить можно только выполняющуюся задачу",
    )
    if task.status is TaskStatus.AWAITING_LIMIT:
        if not await pause_limit_wait(db_session, task_id=task_id):
            raise ConflictError("Эту задачу в ожидании лимита приостановить нельзя")
        return
    await _send_task_control(task_id, TaskControlCommand.PAUSE)


@router.post("/{task_id}/resume", status_code=202)
async def resume_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    task = await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        require_status(task, frozenset({TaskStatus.PAUSED}), "Задача не на паузе")
        await _send_task_control(task_id, TaskControlCommand.RESUME)


@router.post("/{task_id}/stop", status_code=202)
async def stop_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """
    Прервать текущую ноду и оставить задачу на паузе, без пуша и завершения.
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    allowed = frozenset({TaskStatus.IN_PROGRESS, TaskStatus.AWAITING_LIMIT})
    require_status(task, allowed, "Остановить можно только выполняющуюся задачу")
    # cancel_task_runs фиксирует свою транзакцию: блокировка решения — после него.
    await cancel_task_runs(db_session, task_id)
    task = await lock_manual_task(db_session, task_id)
    require_status(task, allowed, "Задача уже завершает выполнение")
    if task.manual_requests_closed and not await has_active_manual_request(db_session, task_id):
        raise ConflictError("Задача уже завершает выполнение")
    if task.status is TaskStatus.AWAITING_LIMIT:
        stopped = await stop_limit_wait(db_session, task=task, complete=False)
        if stopped.status is TaskStatus.PAUSED:
            restore_paused_task.delay(str(task_id))
        return
    await _send_task_control(task_id, TaskControlCommand.INTERRUPT)


@router.post("/{task_id}/complete", status_code=202)
async def complete_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """
    Явное завершение доступно только до запуска либо на свободной паузе.
    """
    await get_task_or_404(db_session, task_id, current_user)
    task = await lock_manual_task(db_session, task_id)
    await ensure_manual_requests_drained(db_session, task_id)
    if task.status in PRE_LAUNCH_STATUSES:
        async with redis_connection() as redis_client:
            await change_task_status_manually(
                db_session, redis_client, task=task, to_status=TaskStatus.DONE
            )
        wake_task_dispatcher()
        return
    if not await can_restore_paused_session(db_session, task):
        raise ConflictError("Сначала остановите текущее выполнение задачи")
    if task.manual_requests_closed:
        raise ConflictError("Задача уже завершает выполнение")
    await _send_task_control(task_id, TaskControlCommand.STOP)


@router.post("/{task_id}/remote-control/reconnect", status_code=202)
async def reconnect_remote_control(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """
    Раздел 6.5: новая попытка поднять мост `/remote-control`. Сессией
    владеет воркер — он пересоздаст процесс CLI между ходами и обновит
    `remote_control_status`; восстановление моста не гарантируется.
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        async with redis_connection() as redis_client:
            await start_bridge_reconnect(db_session, task=task, redis_client=redis_client)


@router.post("/{task_id}/cancel", response_model=TaskResponse)
async def cancel_queued_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> Task:
    """
    Раздел 14.2 «Отменить постановку»: `queued` -> статус, из которого задача
    ушла (`cancel_target_status`: из очереди — в `defined`). Celery-таск, уже стоящий
    в очереди, проиграет compare-and-swap захвата и ничего не сделает.
    Автозапуск выключается — иначе ближайшая проверка расписания (раздел
    12.2) поставила бы задачу в очередь снова.
    """
    task = await get_task_or_404(db_session, task_id, current_user)
    try:
        updated = await transition_task_status(
            db_session=db_session,
            task_id=task_id,
            from_status=TaskStatus.QUEUED,
            to_status=cancel_target_status(task.queued_from_status),
            extra_values={"auto_start_enabled": False, "queued_from_status": None},
        )
    except ConflictError as exc:
        raise ConflictError("Задача уже не в очереди — сессия запущена или отменена") from exc
    await db_session.refresh(updated)
    wake_task_dispatcher()
    return updated
