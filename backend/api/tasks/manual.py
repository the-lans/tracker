"""
Решения в виджете, свободный промт, промты библиотеки и очередь ручных
запросов (раздел 7, 8, 9.6 ТЗ).
"""

from __future__ import annotations

import uuid
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_current_user
from api.schemas import (
    DecisionRequest,
    FreeformPromptRequest,
    InjectionResultResponse,
    LibraryPromptAddRequest,
    ManualRequestResponse,
    TaskLibraryPromptListItem,
    TaskLibraryPromptResponse,
)
from api.tasks.common import (
    ACTIVE_REQUEST_STATUSES,
    TASKS_PREFIX,
    TASKS_TAGS,
    get_task_or_404,
    require_status,
    wake_session_for_request,
)
from db.models.enums import ManualRequestStatus, TaskStatus
from db.models.pipelines import Node
from db.models.prompts import TaskLibraryPrompt, TaskManualRequestQueue
from db.models.users import User
from db.session import get_session
from services.access import get_node_for_user, get_or_404, get_task_record_or_404
from services.errors import ConflictError
from services.maintenance import work_admission
from services.manual_queue import (
    attach_library_prompt,
    cancel_manual_request,
    detach_library_prompt,
    enqueue_freeform_prompt_run,
    enqueue_library_prompt_run,
)
from services.plan_mode import record_user_decision
from services.prompt_injection import (
    InjectionAction,
    InjectionReply,
    InjectionUnavailableError,
    send_injection_command,
)
from services.redis_connection import redis_connection
from services.task_control import request_manual_stop
from services.task_status import MANUAL_REQUEST_STATUSES

router = APIRouter(prefix=TASKS_PREFIX, tags=TASKS_TAGS)


@router.post("/{task_id}/decision", status_code=204)
async def submit_decision(
    task_id: uuid.UUID,
    body: DecisionRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Раздел 9.6: один и тот же путь для решения по плану И для ответа на
    обычный уточняющий вопрос — атомарно записывает решение и будит
    ожидающий Celery-таск через Redis pub/sub (раздел 9.6, "asyncio.Event/
    эквивалент")."""
    task = await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        async with redis_connection() as redis_client:
            await record_user_decision(
                db_session,
                task=task,
                node_log_id=body.node_log_id,
                decision_id=body.decision_id,
                option_id=body.option_id,
                feedback_text=body.feedback_text,
                redis_client=redis_client,
            )


@router.post("/{task_id}/freeform", response_model=ManualRequestResponse, status_code=201)
async def submit_freeform_prompt(
    task_id: uuid.UUID,
    body: FreeformPromptRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> ManualRequestResponse:
    task = await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        require_status(task, MANUAL_REQUEST_STATUSES, "Сессия задачи не активна (раздел 8.2)")
        request = await enqueue_freeform_prompt_run(
            db_session,
            task_id=task_id,
            raw_prompt_text=body.raw_prompt_text,
            requested_by=current_user.id,
        )
        await wake_session_for_request(task)
        return ManualRequestResponse.model_validate(request)


@router.post(
    "/{task_id}/library-prompts",
    response_model=TaskLibraryPromptResponse,
    status_code=201,
)
async def add_library_prompt(
    task_id: uuid.UUID,
    body: LibraryPromptAddRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> TaskLibraryPrompt:
    await get_task_or_404(db_session, task_id, current_user)
    node = await get_node_for_user(db_session, body.node_id, user=current_user)
    return await attach_library_prompt(
        db_session,
        task_id=task_id,
        node=node,
        added_by=current_user.id,
    )


@router.post(
    "/{task_id}/library-prompts/{task_library_prompt_id}/run",
    response_model=ManualRequestResponse,
    status_code=201,
)
async def run_library_prompt(
    task_id: uuid.UUID,
    task_library_prompt_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> ManualRequestResponse:
    task = await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        require_status(task, MANUAL_REQUEST_STATUSES, "Сессия задачи не активна (раздел 8.2)")
        task_library_prompt = await get_task_record_or_404(
            db_session,
            TaskLibraryPrompt,
            task_library_prompt_id,
            task_id=task_id,
            not_found=f"Промт {task_library_prompt_id} не найден у этой задачи",
        )
        node = await get_or_404(
            db_session,
            Node,
            task_library_prompt.node_id,
            not_found=f"Нода {task_library_prompt.node_id} не найдена",
        )

        request = await enqueue_library_prompt_run(
            db_session,
            task_library_prompt=task_library_prompt,
            node=node,
            requested_by=current_user.id,
        )
        await wake_session_for_request(task)
        return ManualRequestResponse.model_validate(request)


@router.delete("/{task_id}/library-prompts/{task_library_prompt_id}", status_code=204)
async def remove_library_prompt(
    task_id: uuid.UUID,
    task_library_prompt_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    await get_task_or_404(db_session, task_id, current_user)
    await detach_library_prompt(
        db_session, task_id=task_id, task_library_prompt_id=task_library_prompt_id
    )


@router.get("/{task_id}/library-prompts", response_model=list[TaskLibraryPromptListItem])
async def list_library_prompts_of_task(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> list[TaskLibraryPromptListItem]:
    """Раздел 7.3, 15.2: таблица системных промтов задачи."""
    await get_task_or_404(db_session, task_id, current_user)
    stmt = (
        sa.select(TaskLibraryPrompt, Node)
        .join(Node, Node.id == TaskLibraryPrompt.node_id)
        .where(TaskLibraryPrompt.task_id == task_id)
        .order_by(TaskLibraryPrompt.added_at, TaskLibraryPrompt.id)
    )
    rows = (await db_session.execute(stmt)).all()
    active_stmt = (
        sa.select(TaskManualRequestQueue.node_id, TaskManualRequestQueue.id)
        .where(
            TaskManualRequestQueue.task_id == task_id,
            TaskManualRequestQueue.node_id.is_not(None),
            TaskManualRequestQueue.command_name.is_(None),
            TaskManualRequestQueue.status.in_(ACTIVE_REQUEST_STATUSES),
        )
        .order_by(TaskManualRequestQueue.requested_at)
    )
    # Самый старый активный запрос промта — тот, что выполнится (или
    # выполняется) первым: его и останавливает кнопка ■.
    active_by_node: dict[uuid.UUID, uuid.UUID] = {}
    for node_id, request_id in (await db_session.execute(active_stmt)).all():
        if node_id is not None:
            active_by_node.setdefault(node_id, request_id)
    return [
        TaskLibraryPromptListItem(
            id=task_library_prompt.id,
            node_id=node.id,
            last_run_status=task_library_prompt.last_run_status,
            last_run_at=task_library_prompt.last_run_at,
            name=node.name,
            node_type=node.node_type,
            active_request_id=active_by_node.get(node.id),
        )
        for task_library_prompt, node in rows
    ]


@router.get("/{task_id}/manual-queue", response_model=list[ManualRequestResponse])
async def list_active_manual_requests(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> list[TaskManualRequestQueue]:
    """Раздел 15.2: индикатор «В очереди» — запросы, ещё не завершённые."""
    await get_task_or_404(db_session, task_id, current_user)
    stmt = (
        sa.select(TaskManualRequestQueue)
        .where(
            TaskManualRequestQueue.task_id == task_id,
            TaskManualRequestQueue.status.in_(ACTIVE_REQUEST_STATUSES),
        )
        .order_by(TaskManualRequestQueue.requested_at)
    )
    return list((await db_session.execute(stmt)).scalars().all())


@router.post("/{task_id}/manual-queue/{request_id}/stop", status_code=202)
async def stop_manual_request(
    task_id: uuid.UUID,
    request_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    """Кнопка ■ (раздел 7.3): для `queued` — отмена из очереди, для
    выполняющегося запроса — прерывание силами воркера."""
    await get_task_or_404(db_session, task_id, current_user)
    request = await get_task_record_or_404(
        db_session,
        TaskManualRequestQueue,
        request_id,
        task_id=task_id,
        not_found=f"Запрос {request_id} не найден у этой задачи",
    )
    if request.status is ManualRequestStatus.QUEUED:
        await cancel_manual_request(db_session, request)
        return
    if request.status is not ManualRequestStatus.PROCESSING:
        raise ConflictError("Запрос уже завершён — останавливать нечего")
    async with redis_connection() as redis_client:
        await request_manual_stop(redis_client, task_id, request_id)


async def _injection_result(
    db_session: AsyncSession,
    current_user: User,
    task_id: uuid.UUID,
    action: InjectionAction,
) -> InjectionResultResponse:
    task = await get_task_or_404(db_session, task_id, current_user)
    require_status(
        task,
        frozenset({TaskStatus.IN_PROGRESS}),
        "Влить промт в текущий ход можно, пока агент работает над задачей",
    )
    async with redis_connection() as redis_client:
        try:
            reply: InjectionReply = await send_injection_command(redis_client, task_id, action)
        except InjectionUnavailableError as exc:
            raise ConflictError(
                "Сессия задачи не ответила: она ещё запускается или занята — повторите позже",
            ) from exc
    return InjectionResultResponse(
        ok=reply.ok,
        request_id=uuid.UUID(reply.request_id) if reply.request_id else None,
        reason=reply.reason,
        message=reply.message,
    )


@router.post("/{task_id}/manual-queue/inject", response_model=InjectionResultResponse)
async def inject_manual_request(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> InjectionResultResponse:
    """
    «Влить в текущий ход» (раздел 7.3): ближайший обычный текстовый промт очереди
    уходит в идущий ход агента сейчас. Команды и промты библиотеки пропускаются.
    """
    await get_task_or_404(db_session, task_id, current_user)
    async with work_admission():
        return await _injection_result(db_session, current_user, task_id, InjectionAction.INJECT)


@router.post("/{task_id}/manual-queue/inject/cancel", response_model=InjectionResultResponse)
async def cancel_injected_request(
    task_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> InjectionResultResponse:
    """
    «Отменить» (раздел 7.3): последний влитый промт возвращается в очередь, если его не взяли.
    """
    return await _injection_result(db_session, current_user, task_id, InjectionAction.CANCEL)


@router.delete("/{task_id}/manual-queue/{request_id}", status_code=204)
async def cancel_manual_queue_request(
    task_id: uuid.UUID,
    request_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> None:
    await get_task_or_404(db_session, task_id, current_user)
    request = await get_task_record_or_404(
        db_session,
        TaskManualRequestQueue,
        request_id,
        task_id=task_id,
        not_found=f"Запрос {request_id} не найден у этой задачи",
    )
    await cancel_manual_request(db_session, request)
