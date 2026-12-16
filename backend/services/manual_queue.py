"""Библиотека промтов, очередь ручных запросов, свободный промт (раздел 7, 8 ТЗ).

API (этап 12) только СОЗДАЁТ запись здесь и публикует Redis-сигнал
(`services.task_signal.publish_task_signal`) — фактическое выполнение
происходит на стороне долгоживущего Celery-таска, владеющего сессией
(архитектурное решение А плана реализации): "сессия свободна -> выполнить
немедленно" и "сессия занята -> в очередь" неразличимы с точки зрения API —
разница только в том, когда оркестратор доберётся до записи (раздел 7.3:
"сразу по завершении текущего занимающего сессию обращения... прежде чем
переходить к следующей ноде пайплайна").

Ни библиотечные, ни свободные промты не проходят через retry (раздел 7.4,
7.5, 11.7: "не применяется... к запускам из библиотеки") — единственная
попытка, таймаут `timeout_seconds` (по умолчанию, раздел 8, — для
свободного промта, у которого нет своей ноды) переводит запись в `failed`.
"""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import sqlalchemy as sa

from app_logging.config import get_logger
from db.models.enums import (
    LibraryPromptRunStatus,
    ManualRequestStatus,
    ManualRequestType,
    NodeLogTriggerType,
    NodeType,
    TaskStatus,
)
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.prompts import TaskLibraryPrompt, TaskManualRequestQueue
from db.models.tasks import Task
from db.queries.manual_requests import active_prompt_request
from services.access import get_task_record_or_404
from services.distributed_lock import LockNotAcquiredError, acquire_task_operation_lock
from services.errors import ConflictError, NotFoundError, ValidationError
from services.integrity import ensure_library_prompt_attachable
from services.library_commands import load_snapshot, render_command
from services.library_links import COMMAND_ARGUMENTS_ENV
from services.limit_wait import LimitGate, check_limit_gate, manual_request_node_type
from services.maintenance import maintenance_active, work_admission
from services.manual_admission import ensure_manual_requests_open, lock_manual_task
from services.node_runs import apply_node_outcome, mark_node_log_stopped, start_node_log
from services.nodes.dispatch import (
    execute_llm_node_with_timeout,
    execute_node,
    logged_prompt,
    record_sdk_failure,
    resolve_node_prompt_or_none,
    resolve_script_env_or_none,
    sent_prompt,
)
from services.notifications import NotificationEvent, notify_task_event
from services.parent_summary import run_parent_summary_request
from services.pipeline_orchestrator import StopGuard, run_node_execution
from services.session_heartbeat import require_session_owner
from services.system_settings import resolve_execution_settings, resolve_runner_image
from services.task_control import clear_manual_stop, is_manual_stop_requested
from services.task_launch import ensure_llm_for_request, requires_llm_account
from services.task_status import SESSION_ACTIVE_STATUSES, transition_task_status
from services.template_context import RenderedText, render_for_task
from services.templating import (
    RenderScope,
    is_slash_command_text,
    validate_template_variables,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from pathlib import Path

    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from clients.agent_session import AgentSession as ClaudeCodeSession
    from services.nodes.dispatch import NodeExecutionOutcome
    from services.plan_mode import ActiveNodeContext

# Раздел 17.5: "Обработка очереди task_manual_request_queue обязана быть
# защищена той же распределённой блокировкой, что и обращения к сессии."
MANUAL_QUEUE_LOCK_OPERATION = "manual_queue"

_LOG_SOURCE = "manual_queue"
logger = get_logger(_LOG_SOURCE)

# Раздел 7.2: "Типы clear_context и plan_prompt для библиотеки бессмысленны
# (это разовые пайплайн-действия) и не должны предлагаться при создании
# библиотечного промта."
LIBRARY_FORBIDDEN_NODE_TYPES = frozenset({NodeType.CLEAR_CONTEXT, NodeType.PLAN_PROMPT})


async def attach_library_prompt(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    node: Node,
    added_by: uuid.UUID,
) -> TaskLibraryPrompt:
    """Раздел 7.3: промт из библиотеки добавляется в список задачи; архивный — нет."""
    ensure_library_prompt_attachable(node)
    await lock_manual_task(db_session, task_id)
    existing = await db_session.scalar(
        sa.select(TaskLibraryPrompt).where(
            TaskLibraryPrompt.task_id == task_id,
            TaskLibraryPrompt.node_id == node.id,
        )
    )
    if existing is not None:
        await db_session.commit()
        return existing
    task_library_prompt = TaskLibraryPrompt(
        task_id=task_id,
        node_id=node.id,
        added_by=added_by,
        added_at=datetime.now(UTC),
    )
    db_session.add(task_library_prompt)
    await db_session.commit()
    return task_library_prompt


async def detach_library_prompt(
    db_session: AsyncSession, *, task_id: uuid.UUID, task_library_prompt_id: uuid.UUID
) -> None:
    await lock_manual_task(db_session, task_id)
    prompt = await get_task_record_or_404(
        db_session,
        TaskLibraryPrompt,
        task_library_prompt_id,
        task_id=task_id,
        not_found=f"Промт {task_library_prompt_id} не найден у этой задачи",
    )
    if await active_prompt_request(db_session, task_id=task_id, node_id=prompt.node_id):
        raise ConflictError("Остановите запуск промта перед удалением из списка")
    await db_session.delete(prompt)
    await db_session.commit()


def _add_queued_request(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    request_type: ManualRequestType,
    requested_by: uuid.UUID,
    node_id: uuid.UUID | None = None,
    raw_prompt_text: str | None = None,
) -> TaskManualRequestQueue:
    """
    Новый запрос в конце FIFO-очереди задачи (правило 1); коммитит вызывающий.
    """
    request = TaskManualRequestQueue(
        task_id=task_id,
        request_type=request_type,
        node_id=node_id,
        raw_prompt_text=raw_prompt_text,
        requested_by=requested_by,
        status=ManualRequestStatus.QUEUED,
        requested_at=datetime.now(UTC),
    )
    db_session.add(request)
    return request


async def enqueue_library_prompt_run(
    db_session: AsyncSession,
    *,
    task_library_prompt: TaskLibraryPrompt,
    node: Node,
    requested_by: uuid.UUID,
) -> TaskManualRequestQueue:
    task = await lock_manual_task(db_session, task_library_prompt.task_id)
    ensure_manual_requests_open(task)
    # Удаление из списка и запуск используют одну блокировку задачи.
    # Перечитываем привязку после захвата: её могли удалить после чтения в API.
    attached = await db_session.get(
        TaskLibraryPrompt, task_library_prompt.id, populate_existing=True
    )
    if attached is None:
        raise NotFoundError("Промт не найден у этой задачи")
    existing = await active_prompt_request(db_session, task_id=task.id, node_id=node.id)
    if existing is not None:
        raise ConflictError("Промт уже выполняется или ожидает выполнения")
    if node.node_type in LIBRARY_FORBIDDEN_NODE_TYPES:
        raise ValidationError(f"Тип ноды {node.node_type} недопустим для библиотеки промтов")
    await ensure_llm_for_request(db_session, task, needs_llm=requires_llm_account(node))
    request = _add_queued_request(
        db_session,
        task_id=task_library_prompt.task_id,
        request_type=ManualRequestType.LIBRARY_PROMPT,
        requested_by=requested_by,
        node_id=node.id,
    )
    attached.last_run_status = LibraryPromptRunStatus.QUEUED
    await db_session.commit()
    logger.info(
        "library_prompt_enqueued",
        task_id=str(task_library_prompt.task_id),
        node_id=str(node.id),
    )
    return request


async def enqueue_freeform_prompt_run(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    raw_prompt_text: str,
    requested_by: uuid.UUID,
) -> TaskManualRequestQueue:
    # Раздел 8.2: "{{node.*}}" недоступны свободному полю ввода — проверяется
    # здесь же, до постановки в очередь, а не только на предпросмотре.
    task = await lock_manual_task(db_session, task_id)
    validate_template_variables(raw_prompt_text, scope=RenderScope.FREEFORM)
    ensure_manual_requests_open(task)
    await ensure_llm_for_request(db_session, task, needs_llm=True)
    request = _add_queued_request(
        db_session,
        task_id=task_id,
        request_type=ManualRequestType.FREEFORM_PROMPT,
        requested_by=requested_by,
        raw_prompt_text=raw_prompt_text,
    )
    await db_session.commit()
    logger.info("freeform_prompt_enqueued", task_id=str(task_id))
    return request


async def render_freeform_prompt(
    db_session: AsyncSession,
    *,
    task: Task,
    text: str,
) -> RenderedText:
    """
    Раздел 8.2: переменные раздела 5 (кроме `{{node.*}}`) подставляются
    непосредственно перед отправкой (5.1); слэш-команда уходит буквально.

    Та же функция отвечает и предпросмотру — пользователь видит ровно то,
    что получит сессия.
    """
    if is_slash_command_text(text):
        return RenderedText.literal(text)
    return await render_for_task(db_session, task=task, template=text)


_ACTIVE_REQUEST_STATUSES = (ManualRequestStatus.QUEUED, ManualRequestStatus.PROCESSING)


async def _settle_cancelled_library_prompt(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    node_id: uuid.UUID | None,
) -> None:
    """
    Раздел 7.3: отменённый запрос не оставляет промт «в очереди». Если у
    промта в задаче не осталось других запросов, его статус — `stopped`
    (кнопка ■ для запроса в очереди равна отмене).
    """
    if node_id is None:
        return
    still_active = await db_session.scalar(
        sa.select(TaskManualRequestQueue.id)
        .where(
            TaskManualRequestQueue.task_id == task_id,
            TaskManualRequestQueue.node_id == node_id,
            TaskManualRequestQueue.command_name.is_(None),
            TaskManualRequestQueue.status.in_(_ACTIVE_REQUEST_STATUSES),
        )
        .limit(1),
    )
    if still_active is not None:
        return
    await db_session.execute(
        sa.update(TaskLibraryPrompt)
        .where(
            TaskLibraryPrompt.task_id == task_id,
            TaskLibraryPrompt.node_id == node_id,
            TaskLibraryPrompt.last_run_status == LibraryPromptRunStatus.QUEUED,
        )
        .values(last_run_status=LibraryPromptRunStatus.STOPPED),
    )


async def cancel_manual_request(
    db_session: AsyncSession,
    request: TaskManualRequestQueue,
) -> None:
    """Раздел 7.3: "Пользователь может отменить ещё не обработанный запрос"."""
    cancelled = await db_session.scalar(
        sa.update(TaskManualRequestQueue)
        .where(
            TaskManualRequestQueue.id == request.id,
            TaskManualRequestQueue.status == ManualRequestStatus.QUEUED,
        )
        .values(status=ManualRequestStatus.CANCELLED, processed_at=datetime.now(UTC))
        .returning(TaskManualRequestQueue.id)
        .execution_options(synchronize_session=False)
    )
    if cancelled is None:
        await db_session.refresh(request)
        raise ConflictError("Запрос уже обрабатывается или завершён — отмена недоступна")
    await db_session.refresh(request)
    if request.command_name is None:
        await _settle_cancelled_library_prompt(
            db_session,
            task_id=request.task_id,
            node_id=request.node_id,
        )
    await db_session.commit()


def _activate_context(
    active_node_context: ActiveNodeContext | None,
    *,
    node_log: NodeLog,
    task: Task,
    request_id: uuid.UUID,
) -> None:
    """
    Вопрос агента во время ручного запроса (раздел 9.6) и потоковый вывод
    (раздел 15.2) адресуются записи этого запроса.
    """
    if active_node_context is not None:
        active_node_context.activate(
            node_log_id=node_log.id,
            task_id=task.id,
            manual_request_id=request_id,
        )


async def _run_stoppable_request(
    *,
    execution: Awaitable[NodeExecutionOutcome],
    db_session: AsyncSession,
    node_log: NodeLog,
    request: TaskManualRequestQueue,
    node_type: NodeType | None,
    claude_session: ClaudeCodeSession,
    redis_client: Redis,
) -> NodeExecutionOutcome | None:
    """
    Выполнение ручного запроса; ``None`` — его остановили кнопкой ■ этого
    запроса (раздел 7.3) или «Остановить» всей задачи (14.2).
    """
    guard = StopGuard(redis_client=redis_client, task_id=request.task_id)

    async def stop_requested() -> bool:
        if await is_manual_stop_requested(redis_client, request.task_id, request.id):
            return True
        return await guard.is_stop_requested()

    return await run_node_execution(
        execution=execution,
        node_type=node_type,
        claude_session=claude_session,
        stop_guard=guard,
        db_session=db_session,
        node_log=node_log,
        is_stop_requested=stop_requested,
    )


def _settle_library_prompt_run(
    task_library_prompt: TaskLibraryPrompt | None,
    *,
    status: LibraryPromptRunStatus,
    node_log: NodeLog,
) -> None:
    """Итог запуска в таблице системных промтов задачи (раздел 7.3)."""
    if task_library_prompt is not None:
        task_library_prompt.last_run_status = status
        task_library_prompt.last_run_at = node_log.finished_at


async def _run_library_prompt(
    db_session: AsyncSession,
    *,
    task: Task,
    request: TaskManualRequestQueue,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    redis_client: Redis,
    active_node_context: ActiveNodeContext | None,
) -> None:
    assert request.node_id is not None
    snapshot = load_snapshot(request) if request.command_snapshot_encrypted else None
    node = snapshot.to_node(request) if snapshot else await db_session.get(Node, request.node_id)
    if node is None:
        message = f"Нода библиотечного промта {request.node_id} не найдена"
        raise ValueError(message)

    task_library_prompt_stmt = sa.select(TaskLibraryPrompt).where(
        TaskLibraryPrompt.task_id == task.id,
        TaskLibraryPrompt.node_id == node.id,
    )
    task_library_prompt = None if snapshot else await db_session.scalar(task_library_prompt_stmt)
    if task_library_prompt is not None:
        task_library_prompt.last_run_status = LibraryPromptRunStatus.RUNNING

    # `{{node.*}}` в промтах библиотеки недоступны (раздел 5.1): у них нет
    # «предыдущей ноды».
    prompt = (
        await render_command(db_session, task=task, request=request, snapshot=snapshot)
        if snapshot
        else await resolve_node_prompt_or_none(db_session, node=node, task=task)
    )
    script_env = await resolve_script_env_or_none(db_session, node=node, task=task)
    if snapshot and node.node_type is NodeType.SCRIPT:
        script_env = {**(script_env or {}), COMMAND_ARGUMENTS_ENV: snapshot.raw_arguments}
    node_log = await start_node_log(
        db_session,
        NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.LIBRARY_MANUAL,
            triggered_by=request.requested_by,
            rendered_prompt=logged_prompt(node, prompt),
            command_name=request.command_name,
            command_revision=request.command_revision,
        ),
    )
    _activate_context(active_node_context, node_log=node_log, task=task, request_id=request.id)

    outcome = await _run_stoppable_request(
        execution=execute_node(
            node,
            prompt=sent_prompt(prompt),
            claude_session=claude_session,
            repos_path=repos_path,
            timeout_seconds=(await resolve_execution_settings(db_session)).timeout_seconds,
            db_session=db_session,
            node_log_id=node_log.id,
            runner_image=await resolve_runner_image(db_session, node),
            script_env=script_env,
            script_args=tuple(snapshot.arguments) if snapshot else (),
        ),
        db_session=db_session,
        node_log=node_log,
        request=request,
        node_type=node.node_type,
        claude_session=claude_session,
        redis_client=redis_client,
    )

    if outcome is None:
        await db_session.refresh(node_log)
        mark_node_log_stopped(node_log, node_type=node.node_type, claude_session=claude_session)
        _settle_library_prompt_run(
            task_library_prompt,
            status=LibraryPromptRunStatus.STOPPED,
            node_log=node_log,
        )
        await db_session.commit()
        logger.info("library_prompt_run_stopped", node_id=str(node.id))
        return

    apply_node_outcome(node_log, outcome, claude_session=claude_session)
    _settle_library_prompt_run(
        task_library_prompt,
        status=LibraryPromptRunStatus.SUCCESS if outcome.success else LibraryPromptRunStatus.FAILED,
        node_log=node_log,
    )

    await db_session.commit()
    await record_sdk_failure(outcome, task_id=task.id, node_id=node.id, source=_LOG_SOURCE)
    logger.info(
        "library_prompt_run_finished",
        node_id=str(node.id),
        success=outcome.success,
        error=outcome.error_message,
    )
    if not outcome.success:
        await notify_task_event(
            db_session,
            event=NotificationEvent.LIBRARY_PROMPT_FAILED,
            task=task,
            detail=f"{task.code}: промт «{node.name}» завершился с ошибкой",
        )


async def _run_freeform_prompt(
    db_session: AsyncSession,
    *,
    task: Task,
    request: TaskManualRequestQueue,
    claude_session: ClaudeCodeSession,
    redis_client: Redis,
    active_node_context: ActiveNodeContext | None,
) -> None:
    assert request.raw_prompt_text is not None
    prompt = await render_freeform_prompt(db_session, task=task, text=request.raw_prompt_text)
    node_log = await start_node_log(
        db_session,
        NodeLog(
            task_id=task.id,
            trigger_type=NodeLogTriggerType.FREEFORM_MANUAL,
            triggered_by=request.requested_by,
            rendered_prompt=prompt.display,
        ),
    )
    _activate_context(active_node_context, node_log=node_log, task=task, request_id=request.id)

    # Свободный промт (раздел 8) — всегда обычный текст, без своей ноды и
    # без понятия node_type: `execute_node` здесь не подходит (ему нужен
    # реальный Node для диспетчеризации script/LLM), вызывается LLM-ветка
    # напрямую.
    outcome = await _run_stoppable_request(
        execution=execute_llm_node_with_timeout(
            claude_session,
            prompt.text,
            timeout_seconds=(await resolve_execution_settings(db_session)).timeout_seconds,
        ),
        db_session=db_session,
        node_log=node_log,
        request=request,
        node_type=None,
        claude_session=claude_session,
        redis_client=redis_client,
    )

    if outcome is None:
        await db_session.refresh(node_log)
        mark_node_log_stopped(node_log, node_type=None, claude_session=claude_session)
        await db_session.commit()
        logger.info("freeform_prompt_run_stopped")
        return
    apply_node_outcome(node_log, outcome, claude_session=claude_session)
    await db_session.commit()
    await record_sdk_failure(outcome, task_id=task.id, node_id=None, source=_LOG_SOURCE)
    logger.info(
        "freeform_prompt_run_finished",
        success=outcome.success,
        error=outcome.error_message,
    )


async def _process_single_request(
    *,
    db_session: AsyncSession,
    task: Task,
    request: TaskManualRequestQueue,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    redis_client: Redis,
    active_node_context: ActiveNodeContext | None,
) -> bool:
    async with (
        work_admission(wait=True) if task.status is not TaskStatus.IN_PROGRESS else nullcontext()
    ):
        claimed = await db_session.scalar(
            sa.update(TaskManualRequestQueue)
            .where(
                TaskManualRequestQueue.id == request.id,
                TaskManualRequestQueue.status == ManualRequestStatus.QUEUED,
            )
            .values(status=ManualRequestStatus.PROCESSING)
            .returning(TaskManualRequestQueue.id)
            .execution_options(synchronize_session=False)
        )
        await db_session.commit()
        await db_session.refresh(request)
    if claimed is None:
        return False

    was_paused = task.status is TaskStatus.PAUSED
    if was_paused:
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.PAUSED,
            to_status=TaskStatus.IN_PROGRESS,
        )
        await db_session.refresh(task)

    if request.request_type is ManualRequestType.PARENT_SUMMARY:
        # Короткий ход без кнопки ■ (её нет у служебного запроса): «Остановить»
        # задачу подождёт его завершения, не дольше таймаута свободного промта.
        await run_parent_summary_request(
            db_session,
            parent=task,
            request=request,
            claude_session=claude_session,
            redis_client=redis_client,
            timeout_seconds=(await resolve_execution_settings(db_session)).timeout_seconds,
            active_node_context=active_node_context,
        )
    elif request.request_type is ManualRequestType.LIBRARY_PROMPT:
        await _run_library_prompt(
            db_session,
            task=task,
            request=request,
            claude_session=claude_session,
            repos_path=repos_path,
            redis_client=redis_client,
            active_node_context=active_node_context,
        )
    else:
        await _run_freeform_prompt(
            db_session,
            task=task,
            request=request,
            claude_session=claude_session,
            redis_client=redis_client,
            active_node_context=active_node_context,
        )
    if was_paused:
        await require_session_owner()
        try:
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.PAUSED,
            )
        except ConflictError:
            # Остановка или иной переход во время хода имеет приоритет.
            pass
        await db_session.refresh(task)
    await clear_manual_stop(redis_client, task.id, request.id)

    request.status = ManualRequestStatus.DONE
    request.processed_at = datetime.now(UTC)
    await db_session.commit()
    return True


# Верхняя граница на длительность обработки ОДНОГО запроса очереди — с
# запасом относительно любого разумного timeout_seconds ноды/умолчания
# свободного промта, чтобы блокировка не истекла раньше, чем реально
# закончится сама операция (раздел 17.4).
_MANUAL_QUEUE_LOCK_TTL_SECONDS = 3600


async def process_manual_queue_once(
    db_session: AsyncSession,
    *,
    task: Task,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    redis_client: Redis,
    active_node_context: ActiveNodeContext | None = None,
    limit_gate: LimitGate | None = None,
) -> int:
    """Обрабатывает ВСЕ `queued`-запросы FIFO по `requested_at` (раздел 7.3).

    Вызывается оркестратором (раздел 7.3: "прежде чем переходить к
    следующей ноде пайплайна") — не содержит собственного цикла ожидания
    новых запросов, это ответственность внешнего Celery-таска. Каждый
    отдельный запрос защищён распределённой блокировкой (раздел 17.5) —
    если другой процесс уже обрабатывает очередь этой задачи, обработка
    останавливается без ошибки (раздел 17.4: идемпотентность).
    ``limit_gate`` — ворота лимита перед каждым запросом к модели (раздел
    19.7): `LlmLimitWaitError`, а запрос остаётся в `queued` до сброса;
    скрипт библиотеки выполняется и без свободного аккаунта.
    """
    processed = 0
    stop_guard = StopGuard(redis_client=redis_client, task_id=task.id)
    while True:
        if task.status is not TaskStatus.IN_PROGRESS and await maintenance_active(redis_client):
            return processed
        # «Остановить» задачу (раздел 14.2) — оставшиеся запросы ждут
        # перезапуска в `queued`, а не начинаются, чтобы тут же прерваться.
        if await stop_guard.is_stop_requested():
            logger.info("manual_queue_processing_stopped", task_id=str(task.id))
            return processed
        stmt = (
            sa.select(TaskManualRequestQueue)
            .where(
                TaskManualRequestQueue.task_id == task.id,
                TaskManualRequestQueue.status == ManualRequestStatus.QUEUED,
            )
            .order_by(TaskManualRequestQueue.requested_at)
            .limit(1)
        )
        request = await db_session.scalar(stmt)
        if request is None:
            return processed
        await check_limit_gate(
            limit_gate,
            node_type=await manual_request_node_type(db_session, request),
        )
        try:
            async with acquire_task_operation_lock(
                redis_client,
                task_id=task.id,
                operation=MANUAL_QUEUE_LOCK_OPERATION,
                ttl_seconds=_MANUAL_QUEUE_LOCK_TTL_SECONDS,
            ):
                await require_session_owner()
                executed = await _process_single_request(
                    db_session=db_session,
                    task=task,
                    request=request,
                    claude_session=claude_session,
                    repos_path=repos_path,
                    redis_client=redis_client,
                    active_node_context=active_node_context,
                )
        except LockNotAcquiredError:
            logger.info("manual_queue_processing_already_in_progress", task_id=str(task.id))
            return processed
        processed += int(executed)


# Раздел 16.2: сколько запрос может ждать в очереди задачи без живой сессии.
STALE_QUEUED_REQUEST_AGE = timedelta(minutes=30)
# Сессия жива или вот-вот начнётся (в том числе после сброса лимита) — её
# очередь обработает воркер.
_TASK_STATUSES_WITH_LIVE_SESSION = (
    TaskStatus.QUEUED,
    TaskStatus.AWAITING_LIMIT,
    *SESSION_ACTIVE_STATUSES,
)


async def expire_stale_manual_queue_requests(
    db_session: AsyncSession,
    *,
    older_than: datetime,
) -> list[uuid.UUID]:
    """
    Раздел 16.2: `expire_stale_manual_queue_requests`.

    Отменяет запросы, зависшие в `queued` дольше разумного порога —
    ``older_than`` уже вычислен вызывающим кодом (периодической задачей,
    её Celery-обёртка) как "сейчас минус порог".

    Зависшим считается только запрос задачи без живой сессии: у задачи в
    работе, на паузе или в ожидании решения он дождётся своей очереди, даже
    если впереди долгая нода с повторами или решение пользователя.

    Раздел 17.4: перевод `queued -> cancelled` — один `UPDATE ... RETURNING`
    с условием на текущий статус. Если два запуска пересеклись (ручной
    «Запустить сейчас» поверх расписания), запрос отменит и уведомит автора
    только один из них.
    """
    stmt = (
        sa.update(TaskManualRequestQueue)
        .where(
            TaskManualRequestQueue.status == ManualRequestStatus.QUEUED,
            TaskManualRequestQueue.requested_at < older_than,
            TaskManualRequestQueue.task_id.in_(
                sa.select(Task.id).where(
                    Task.status.not_in(_TASK_STATUSES_WITH_LIVE_SESSION),
                    # Чат в «Уточняется» обработает свою очередь сам (раздел 14.4).
                    Task.chat_active == sa.false(),
                ),
            ),
        )
        .values(status=ManualRequestStatus.CANCELLED, processed_at=datetime.now(UTC))
        .returning(
            TaskManualRequestQueue.id,
            TaskManualRequestQueue.task_id,
            TaskManualRequestQueue.node_id,
        )
        .execution_options(synchronize_session="fetch")
    )
    expired = list((await db_session.execute(stmt)).all())
    if not expired:
        return []
    for _, task_id, node_id in expired:
        await _settle_cancelled_library_prompt(db_session, task_id=task_id, node_id=node_id)
    await db_session.commit()
    for request_id, task_id, _ in expired:
        logger.info(
            "manual_queue_request_expired",
            request_id=str(request_id),
            task_id=str(task_id),
        )
        task = await db_session.get(Task, task_id)
        if task is not None:
            await notify_task_event(
                db_session,
                event=NotificationEvent.MANUAL_QUEUE_REQUEST_EXPIRED,
                task=task,
                detail=f"{task.code}: запрос из очереди отменён по таймауту ожидания",
            )
    return [request_id for request_id, _, _ in expired]


async def clear_recovered_manual_queue_lock(
    db_session: AsyncSession, redis_client: Redis, task_id: uuid.UUID
) -> bool:
    """Только новый владелец, после остановки прежнего контейнера и проверки ходов."""
    await require_session_owner()
    active = await db_session.scalar(
        sa.select(TaskManualRequestQueue.id)
        .where(
            TaskManualRequestQueue.task_id == task_id,
            TaskManualRequestQueue.status.in_(
                (ManualRequestStatus.PROCESSING, ManualRequestStatus.INJECTED)
            ),
        )
        .limit(1)
    )
    if active is not None:
        return False
    key = f"lock:{task_id}:{MANUAL_QUEUE_LOCK_OPERATION}"
    token = await redis_client.get(key)
    if token is None:
        return False
    await require_session_owner()
    removed = await redis_client.eval(
        "if redis.call('get',KEYS[1]) == ARGV[1] then "
        "return redis.call('del',KEYS[1]) else return 0 end",
        1,
        key,
        token,
    )
    return bool(removed)
