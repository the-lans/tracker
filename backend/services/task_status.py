"""Единая точка изменения `tasks.status` (раздел 14, 17.4, 17.5 ТЗ).

Раздел 14.3/план реализации ("Архитектурные решения" не по этому пункту,
но явно в тексте Этапа 9): все статусные переходы задачи консолидируются
здесь, а не разбросаны по сервисам Этапов 5-8. Compare-and-swap (раздел
17.4): переход проверяет, что ТЕКУЩИЙ статус совпадает с ожидаемым "откуда",
прежде чем менять — SQL `UPDATE ... WHERE status = :from_status` в одной
транзакции защищает от гонки, если два процесса одновременно решают
сменить статус одной и той же задачи.

Допустимые переходы (раздел 14.1) — граф диаграммы читается по описаниям
статусов (14.2), а не как строгая линейная цепочка: `plan_review` и
`awaiting_input` оба ответвляются от `in_progress` и оба возвращаются в
него; `rebase_conflict` и `failed` — самостоятельные ветки, а не
последовательные шаги друг после друга.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app_logging.config import get_logger
from db.models.enums import (
    AppLogLevel,
    LibraryPromptRunStatus,
    ManualRequestStatus,
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    TaskStatus,
)
from db.models.logs import AppLog, NodeLog
from db.models.pipelines import Node, TaskNode
from db.models.prompts import TaskLibraryPrompt, TaskManualRequestQueue
from db.models.tasks import Task
from db.models.test_runs import TestRun
from db.queries.manual_requests import (
    active_prompt_request,
    cancel_queued_requests,
    mark_queued_prompt_stopped,
)
from services.errors import ConflictError, ValidationError
from services.maintenance import work_admission
from services.node_history import accepted_plan_text
from services.node_runs import SESSION_ERROR_MESSAGE
from services.notifications import NotificationEvent, notify_task_event
from services.task_control import TaskControlUnavailableError
from tasks.celery_app import celery_app

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("task_status")

CACHE_CLEANUP_DELAY_SECONDS = 30
CACHE_CLEANUP_EXPIRES_SECONDS = 60 * 60

# Раздел 18.2: 4 из 7 обязательных к уведомлению событий — прямые переходы
# статуса задачи, а `transition_task_status` — единственная точка изменения
# `tasks.status` (раздел 14.3/план реализации, этап 9) — поэтому уведомление
# для них естественно живёт здесь, а не размазано по местам вызова.
_NOTIFICATION_EVENTS_BY_STATUS: dict[TaskStatus, NotificationEvent] = {
    TaskStatus.PAUSED: NotificationEvent.PAUSED,
    TaskStatus.AWAITING_INPUT: NotificationEvent.AWAITING_DECISION,
    TaskStatus.PLAN_REVIEW: NotificationEvent.AWAITING_DECISION,
    TaskStatus.FAILED: NotificationEvent.FAILED,
    TaskStatus.DONE: NotificationEvent.DONE,
}

# Раздел 14.1: статусы до запуска — между ними задачу переводит пользователь.
PRE_LAUNCH_STATUSES = frozenset(
    {
        TaskStatus.NEW,
        TaskStatus.REFINING,
        TaskStatus.DEFINED,
        TaskStatus.READY,
        TaskStatus.NIGHT_WORKER,
    },
)
# Раздел 14.4: очередь пользователя — задачи, которые запустит воркер очереди.
QUEUE_STATUSES = frozenset({TaskStatus.READY, TaskStatus.NIGHT_WORKER})
# Раздел 14.4: чат с агентом в «Уточняется» уходит в ожидание решения и возвращается.
REFINING_DECISION_STATUSES = frozenset({TaskStatus.AWAITING_INPUT, TaskStatus.PLAN_REVIEW})
# Раздел 14.2: итог прогона — от перехода в эти статусы считаются сроки архива.
FINAL_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.FAILED})
# Прогон завершён: итоговые статусы и архив, куда задача уходит из них.
FINISHED_STATUSES = FINAL_STATUSES | {TaskStatus.ARCHIVED}
# Перезапустить нельзя — только вернуть в статус до запуска: настройки и
# переменные прогона уже не меняются.
READ_ONLY_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.ARCHIVED})


def _pre_launch_targets(status: TaskStatus) -> frozenset[TaskStatus]:
    """Другие статусы до запуска и `queued` («Выполнить», воркер очереди)."""
    return (PRE_LAUNCH_STATUSES - {status}) | {TaskStatus.QUEUED}


# Раздел 19.7: ход ждёт сброса лимита и возвращается туда, откуда ушёл ждать.
LIMIT_WAIT_RETURN_STATUSES = frozenset(
    {TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.REBASE_CONFLICT, TaskStatus.REFINING},
)
_TO_LIMIT_WAIT = frozenset({TaskStatus.AWAITING_LIMIT})

ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    **{status: _pre_launch_targets(status) for status in PRE_LAUNCH_STATUSES},
    TaskStatus.REFINING: (
        _pre_launch_targets(TaskStatus.REFINING) | REFINING_DECISION_STATUSES | _TO_LIMIT_WAIT
    ),
    # `queued -> статус до запуска` — «Отменить постановку» (раздел 14.2).
    TaskStatus.QUEUED: frozenset({TaskStatus.IN_PROGRESS}) | PRE_LAUNCH_STATUSES,
    TaskStatus.IN_PROGRESS: frozenset(
        {
            TaskStatus.DONE,
            TaskStatus.PAUSED,
            TaskStatus.PLAN_REVIEW,
            TaskStatus.AWAITING_INPUT,
            TaskStatus.REBASE_CONFLICT,
            TaskStatus.FAILED,
            TaskStatus.AWAITING_LIMIT,
        },
    ),
    # «Приостановить» (раздел 14.2): продолжить, остановить или поймать
    # конфликт ребейза, пока задача стоит на паузе. Ручной промт на паузе
    # выполняется сразу и тоже может спросить пользователя.
    TaskStatus.PAUSED: frozenset(
        {
            TaskStatus.IN_PROGRESS,
            TaskStatus.FAILED,
            TaskStatus.REBASE_CONFLICT,
            TaskStatus.PLAN_REVIEW,
            TaskStatus.AWAITING_INPUT,
            TaskStatus.AWAITING_LIMIT,
        },
    ),
    # После решения задача возвращается туда, откуда ушла в ожидание.
    TaskStatus.PLAN_REVIEW: frozenset(
        {TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.REFINING},
    ),
    TaskStatus.AWAITING_INPUT: frozenset(
        {TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.REFINING},
    ),
    TaskStatus.REBASE_CONFLICT: frozenset(
        {TaskStatus.IN_PROGRESS, TaskStatus.FAILED, TaskStatus.AWAITING_LIMIT},
    ),
    # «Остановить» в ожидании завершает задачу.
    TaskStatus.AWAITING_LIMIT: LIMIT_WAIT_RETURN_STATUSES | {TaskStatus.FAILED},
    # `-> статус до запуска` — «Вернуть в новые» и меню статуса (раздел 14.1):
    # сменить пайплайн и запустить заново, в том числе из очереди.
    # `-> archived` — через N дней автора (раздел 14.2, `services/task_archive.py`).
    TaskStatus.FAILED: (
        frozenset({TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.ARCHIVED})
        | PRE_LAUNCH_STATUSES
    ),
    TaskStatus.DONE: PRE_LAUNCH_STATUSES | {TaskStatus.ARCHIVED},
    TaskStatus.ARCHIVED: PRE_LAUNCH_STATUSES,
}


def _queue_values(from_status: TaskStatus, to_status: TaskStatus) -> dict[str, object]:
    """
    Раздел 3.1 `tasks.ready_at`: вход в очередь ставит время постановки, выход
    очищает; переход между `ready` и `night_worker` место в очереди сохраняет.
    """
    if to_status in QUEUE_STATUSES:
        return {} if from_status in QUEUE_STATUSES else {"ready_at": datetime.now(UTC)}
    return {"ready_at": None} if from_status in QUEUE_STATUSES else {}


_FINISHED_RUN_FIELDS = (
    "finished_at",
    "archived_at",
    "archived_from_status",
    "session_cleaned_at",
    "artifacts_cleaned_at",
    "workspace_cache_cleaned_at",
    "workspace_cache_cleanup_attempted_at",
    "workspace_cache_cleanup_cursor",
)


def _finish_values(from_status: TaskStatus, to_status: TaskStatus) -> dict[str, object]:
    """
    Раздел 3.1 `tasks.finished_at`: итог прогона ставит момент завершения,
    уход в архив его сохраняет, новый прогон (перезапуск, возврат в статус до
    запуска) сбрасывает вместе с отметками архива и удаления данных по сроку
    хранения (раздел 6.4, 14.3): у нового прогона свой срок.
    """
    if to_status in FINAL_STATUSES:
        return {"finished_at": datetime.now(UTC)}
    if from_status in FINISHED_STATUSES and to_status not in FINISHED_STATUSES:
        return dict.fromkeys(_FINISHED_RUN_FIELDS)
    return {}


async def lock_task(db_session: AsyncSession, task_id: uuid.UUID) -> Task | None:
    """
    Строка задачи под `SELECT … FOR UPDATE` до конца транзакции, с
    перечитанными полями: решение принимается по актуальному статусу.
    """
    locked: Task | None = await db_session.scalar(
        sa.select(Task)
        .where(Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True),
    )
    return locked


async def _current_run_filter(
    db_session: AsyncSession,
    task_id: uuid.UUID,
) -> list[sa.ColumnElement[bool]]:
    """
    Записи `node_logs` текущего прогона: после «Вернуть в новые»
    (`tasks.reset_at`) прежние выполнения нод не учитываются.
    """
    reset_at = await db_session.scalar(sa.select(Task.reset_at).where(Task.id == task_id))
    return [] if reset_at is None else [NodeLog.started_at >= reset_at]


async def plan_accepted_in_run(db_session: AsyncSession, task_id: uuid.UUID) -> bool:
    """Есть ли принятый план для текущего этапа прогона."""
    return await accepted_plan_text(db_session, task_id) is not None


async def run_started_frontier(db_session: AsyncSession, task: Task) -> int | None:
    """
    Раздел 13.2: наибольший `order_index` ноды, которая уже выполняется или
    выполнялась в текущем прогоне (запись `node_logs` пайплайна), а в ожидании
    лимита — и ждущей ноды (`limit_wait_order_index`), и ноды, которую оркестратор уже
    выбрал, но запись ещё не создал (`claimed_order_index`). Всё, что стоит дальше,
    ещё не начиналось и меняется свободно; `None` — ни одна нода не начата.
    """
    started = await db_session.scalar(
        sa.select(sa.func.max(TaskNode.order_index)).where(
            TaskNode.task_id == task.id,
            NodeLog.task_id == task.id,
            NodeLog.node_id == TaskNode.node_id,
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            *await _current_run_filter(db_session, task.id),
        ),
    )
    waiting = task.limit_wait_order_index if task.status is TaskStatus.AWAITING_LIMIT else None
    positions = [
        position
        for position in (started, waiting, task.claimed_order_index)
        if position is not None
    ]
    return max(positions) if positions else None


async def restart_point_started(db_session: AsyncSession, task: Task) -> bool:
    """
    Раздел 13.2: нода на точке перезапуска (`last_failed_order_index`) уже
    начинала выполняться в текущем прогоне — упала или прервана. После
    остановки на паузе и сбоя за последней нодой точка указывает на ещё не
    начатую ноду или за конец снимка.
    """
    if task.last_failed_order_index is None:
        return False
    stmt = sa.select(
        sa.exists().where(
            TaskNode.task_id == task.id,
            TaskNode.order_index == task.last_failed_order_index,
            NodeLog.task_id == task.id,
            NodeLog.node_id == TaskNode.node_id,
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            *await _current_run_filter(db_session, task.id),
        ),
    )
    return bool(await db_session.scalar(stmt))


async def _ensure_done_invariant(db_session: AsyncSession, task_id: uuid.UUID) -> None:
    """Раздел 17.5: переход в `done` невозможен, пока хотя бы одна включённая
    нода пайплайна не имеет записи `node_logs` со статусом `success`."""
    enabled_node_ids_stmt = sa.select(TaskNode.node_id).where(
        TaskNode.task_id == task_id,
        TaskNode.is_enabled == True,  # noqa: E712 — sa.Boolean-колонка, не Python bool
    )
    enabled_node_ids = set((await db_session.execute(enabled_node_ids_stmt)).scalars().all())
    if not enabled_node_ids:
        return

    succeeded_node_ids_stmt = sa.select(NodeLog.node_id).where(
        NodeLog.task_id == task_id,
        NodeLog.status == NodeLogStatus.SUCCESS,
        NodeLog.node_id.in_(enabled_node_ids),
        *await _current_run_filter(db_session, task_id),
    )
    succeeded_node_ids = set((await db_session.execute(succeeded_node_ids_stmt)).scalars().all())

    missing = enabled_node_ids - succeeded_node_ids
    if missing:
        raise ValidationError(
            f"Переход в done невозможен: {len(missing)} включённых нод(ы) ещё не имеют "
            "успешного выполнения",
        )


async def cancel_queued_task_requests(db_session: AsyncSession, task_id: uuid.UUID) -> None:
    """
    Отменить ещё не начатые запросы в той же транзакции, что остановка.
    """
    cancelled_nodes = await cancel_queued_requests(
        db_session,
        task_id=task_id,
        now=datetime.now(UTC),
    )
    for node_id, command_name in cancelled_nodes:
        if node_id is None or command_name is not None:
            continue
        if await active_prompt_request(db_session, task_id=task_id, node_id=node_id) is None:
            await mark_queued_prompt_stopped(db_session, task_id=task_id, node_id=node_id)


async def transition_task_status(
    *,
    db_session: AsyncSession,
    task_id: uuid.UUID,
    from_status: TaskStatus,
    to_status: TaskStatus,
    failed_order_index: int | None = None,
    extra_values: dict[str, object] | None = None,
    stopped_by_user: bool = False,
    completed_manually: bool = False,
) -> Task:
    """
    Compare-and-swap переход `tasks.status` (раздел 17.4).

    ``failed_order_index`` обязателен при переходе в `failed` (раздел
    17.5: "обязан сохранять точный order_index сбоя в
    tasks.last_failed_order_index") и игнорируется для любого другого
    перехода. ``extra_values`` — поля, меняемые в том же UPDATE, что и
    статус (отмена постановки заодно выключает автозапуск).
    """
    resumes_work = (
        to_status is TaskStatus.IN_PROGRESS and from_status is not TaskStatus.REBASE_CONFLICT
    ) or (
        from_status in (TaskStatus.PLAN_REVIEW, TaskStatus.AWAITING_INPUT)
        and to_status in (TaskStatus.PAUSED, TaskStatus.REFINING)
    )
    async with work_admission(wait=True) if resumes_work else nullcontext():
        if stopped_by_user and (
            to_status is not TaskStatus.DONE
            or from_status
            not in {
                TaskStatus.IN_PROGRESS,
                TaskStatus.PAUSED,
                TaskStatus.AWAITING_LIMIT,
            }
        ):
            raise ValidationError("Ручная остановка недоступна для этого перехода")
        if completed_manually and (
            to_status is not TaskStatus.DONE or from_status not in PRE_LAUNCH_STATUSES
        ):
            raise ValidationError("Ручное завершение недоступно для этого перехода")
        bypass_pipeline = stopped_by_user or completed_manually
        allowed = ALLOWED_TRANSITIONS.get(from_status, frozenset())
        if to_status not in allowed and not bypass_pipeline:
            raise ValidationError(f"Переход {from_status} -> {to_status} запрещён (раздел 14.1)")
        if to_status is TaskStatus.DONE and not bypass_pipeline:
            await _ensure_done_invariant(db_session, task_id)

        values: dict[str, object] = {
            **_queue_values(from_status, to_status),
            **_finish_values(from_status, to_status),
            **(extra_values or {}),
            "status": to_status,
        }
        if to_status is TaskStatus.FAILED:
            if failed_order_index is None:
                raise ValidationError("Переход в failed требует failed_order_index (раздел 17.5)")
            values["last_failed_order_index"] = failed_order_index

        stmt = (
            sa.update(Task)
            .where(Task.id == task_id, Task.status == from_status)
            .values(**values)
            .returning(Task)
        )
        # Начало чата меняет флаг, но оставляет статус refining. Проверка флага
        # в том же UPDATE исключает гонку с start_chat после чтения задачи.
        if from_status is TaskStatus.REFINING and to_status in PRE_LAUNCH_STATUSES | {
            TaskStatus.QUEUED,
            TaskStatus.DONE,
        }:
            stmt = stmt.where(Task.chat_active == sa.false())
        result = await db_session.execute(stmt)
        task = result.scalar_one_or_none()
        if task is None:
            raise ConflictError(
                f"Задача {task_id} уже не в статусе {from_status} — переход отменён "
                "(compare-and-swap, раздел 17.4)",
            )
        if stopped_by_user:
            await cancel_queued_task_requests(db_session, task_id)
            await db_session.execute(
                sa.update(TestRun)
                .where(
                    TestRun.task_id == task_id,
                    TestRun.status.in_(("queued", "agent", "preparing", "running", "retrying")),
                )
                .values(cancel_requested=True)
            )
        await db_session.commit()
    logger.info(
        "task_status_transitioned",
        task_id=str(task_id),
        from_status=from_status,
        to_status=to_status,
    )
    event = (
        NotificationEvent.STOPPED
        if stopped_by_user
        else _NOTIFICATION_EVENTS_BY_STATUS.get(to_status)
    )
    if event is not None:
        await notify_task_event(db_session, event=event, task=task)
    if to_status in FINAL_STATUSES and task.finished_at is not None:
        try:
            await asyncio.to_thread(
                celery_app.send_task,
                "cleanup_finished_task_cache",
                kwargs={"task_id": str(task.id), "finished_at": task.finished_at.isoformat()},
                countdown=CACHE_CLEANUP_DELAY_SECONDS,
                expires=CACHE_CLEANUP_EXPIRES_SECONDS,
            )
        except Exception:
            logger.warning("task_cache_cleanup_enqueue_failed", task_id=str(task.id))
    return task


_UNFINISHED_NODE_LOG_STATUSES = (
    NodeLogStatus.PENDING,
    NodeLogStatus.RUNNING,
    NodeLogStatus.AWAITING_DECISION,
)
_AWAITING_STATUSES = (TaskStatus.AWAITING_INPUT, TaskStatus.PLAN_REVIEW)
# Раздел 8.2: сессией задачи владеет воркер ровно в этих статусах — ручные
# запросы принимаются в её очередь, только пока она активна.
SESSION_ACTIVE_STATUSES = frozenset(
    {
        TaskStatus.IN_PROGRESS,
        TaskStatus.PAUSED,
        TaskStatus.PLAN_REVIEW,
        TaskStatus.AWAITING_INPUT,
        TaskStatus.REBASE_CONFLICT,
    },
)
# Раздел 13.2: у запущенной задачи состав меняется только за границей начатых нод.
RUN_COMPOSITION_STATUSES = SESSION_ACTIVE_STATUSES | {TaskStatus.AWAITING_LIMIT}
# Раздел 8.2, 14.4, 19.7: ручные запросы принимаются у активной сессии, в чате
# «Уточняется» и в ожидании лимита — выполнятся после сброса.
MANUAL_REQUEST_STATUSES = SESSION_ACTIVE_STATUSES | {TaskStatus.REFINING, TaskStatus.AWAITING_LIMIT}
# Статусы, из которых `failed` достижим напрямую (раздел 14.1).
FAILABLE_STATUSES = (TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.REBASE_CONFLICT)


async def pending_pipeline_plan(db_session: AsyncSession, task: Task) -> NodeLog | None:
    if task.status is not TaskStatus.PLAN_REVIEW:
        return None
    return await db_session.scalar(
        sa.select(NodeLog)
        .join(Node, Node.id == NodeLog.node_id)
        .where(
            NodeLog.task_id == task.id,
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            NodeLog.status == NodeLogStatus.AWAITING_DECISION,
            Node.node_type == NodeType.PLAN_PROMPT,
            NodeLog.pending_plan_text.is_not(None),
            *await _current_run_filter(db_session, task.id),
        )
        .order_by(NodeLog.started_at.desc().nulls_last(), NodeLog.id.desc())
        .limit(1)
    )


async def pending_pipeline_question(db_session: AsyncSession, task: Task) -> NodeLog | None:
    if task.status is not TaskStatus.AWAITING_INPUT:
        return None
    return await db_session.scalar(
        sa.select(NodeLog)
        .where(
            NodeLog.task_id == task.id,
            NodeLog.node_id.is_not(None),
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            NodeLog.status == NodeLogStatus.AWAITING_DECISION,
            sa.func.jsonb_typeof(NodeLog.decision_checkpoint["questionnaire"]) == "object",
            *await _current_run_filter(db_session, task.id),
        )
        .order_by(NodeLog.started_at.desc().nulls_last(), NodeLog.id.desc())
        .limit(1)
    )


async def interrupted_pipeline_turn(db_session: AsyncSession, task: Task) -> NodeLog | None:
    if task.status is not TaskStatus.IN_PROGRESS:
        return None
    return await db_session.scalar(
        sa.select(NodeLog)
        .where(
            NodeLog.task_id == task.id,
            NodeLog.node_id.is_not(None),
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            NodeLog.status == NodeLogStatus.RUNNING,
            *await _current_run_filter(db_session, task.id),
        )
        .order_by(NodeLog.started_at.desc().nulls_last(), NodeLog.id.desc())
        .limit(1)
    )


async def can_restore_session(db_session: AsyncSession, task: Task) -> bool:
    return (
        await can_restore_paused_session(db_session, task)
        or (await pending_pipeline_plan(db_session, task)) is not None
        or (await pending_pipeline_question(db_session, task)) is not None
        or (await interrupted_pipeline_turn(db_session, task)) is not None
        or await can_restore_between_nodes(db_session, task)
    )


async def can_restore_paused_session(db_session: AsyncSession, task: Task) -> bool:
    """
    Восстановима пауза между ходами, без запроса с неизвестным результатом.
    """
    if task.status is not TaskStatus.PAUSED:
        return False
    return await _has_no_active_turn(db_session, task)


async def can_restore_between_nodes(db_session: AsyncSession, task: Task) -> bool:
    if task.status is not TaskStatus.IN_PROGRESS:
        return False
    return await _has_no_active_turn(db_session, task)


async def _has_no_active_turn(db_session: AsyncSession, task: Task) -> bool:
    unfinished_node = sa.select(NodeLog.id).where(
        NodeLog.task_id == task.id,
        NodeLog.status.in_(_UNFINISHED_NODE_LOG_STATUSES),
        *await _current_run_filter(db_session, task.id),
    )
    active_request = sa.select(TaskManualRequestQueue.id).where(
        TaskManualRequestQueue.task_id == task.id,
        TaskManualRequestQueue.status.in_(
            (ManualRequestStatus.PROCESSING, ManualRequestStatus.INJECTED),
        ),
    )
    return not bool(
        await db_session.scalar(
            sa.select(
                sa.or_(unfinished_node.exists(), active_request.exists()),
            )
        )
    )


async def first_unfinished_order_index(db_session: AsyncSession, task_id: uuid.UUID) -> int:
    """`order_index` первой включённой ноды без успешного выполнения в текущем прогоне.

    Если все включённые ноды уже успешны (сбой случился после них — например,
    при пуше), возвращает индекс за последней нодой: перезапуск с этой точки
    не повторяет ни одной ноды и сразу переходит к завершению задачи.
    """
    succeeded_node_ids = (
        sa.select(NodeLog.node_id)
        .where(
            NodeLog.task_id == task_id,
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            NodeLog.status == NodeLogStatus.SUCCESS,
            # NOT IN с NULL в подзапросе отбросил бы все строки.
            NodeLog.node_id.is_not(None),
            *await _current_run_filter(db_session, task_id),
        )
        .scalar_subquery()
    )
    unfinished_stmt = sa.select(sa.func.min(TaskNode.order_index)).where(
        TaskNode.task_id == task_id,
        TaskNode.is_enabled == True,  # noqa: E712 — sa.Boolean-колонка, не Python bool
        TaskNode.node_id.not_in(succeeded_node_ids),
    )
    unfinished = (await db_session.execute(unfinished_stmt)).scalar_one_or_none()
    if unfinished is not None:
        return int(unfinished)
    last_stmt = sa.select(sa.func.max(TaskNode.order_index)).where(TaskNode.task_id == task_id)
    last = (await db_session.execute(last_stmt)).scalar_one_or_none()
    return 0 if last is None else int(last) + 1


async def fail_task_from_current_status(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    failed_order_index: int,
) -> bool:
    """
    Переводит задачу в `failed` из того статуса, в котором она сейчас.

    Пока шёл ход, задачу могли поставить на паузу, поймать конфликт ребейза
    или перевести в ожидание решения (раздел 14.1). Из `plan_review` и
    `awaiting_input` прямого перехода в `failed` нет — сначала возврат в
    `in_progress`. `False` — статус уже терминальный или неожиданный.
    """
    task = await db_session.get(Task, task_id, populate_existing=True)
    if task is None:
        return False
    from_status = task.status
    if from_status in _AWAITING_STATUSES:
        await transition_task_status(
            db_session=db_session,
            task_id=task_id,
            from_status=from_status,
            to_status=TaskStatus.IN_PROGRESS,
        )
        from_status = TaskStatus.IN_PROGRESS
    elif from_status not in FAILABLE_STATUSES:
        logger.warning(
            "task_not_failed_unexpected_status",
            task_id=str(task_id),
            status=from_status,
        )
        return False
    await transition_task_status(
        db_session=db_session,
        task_id=task_id,
        from_status=from_status,
        to_status=TaskStatus.FAILED,
        failed_order_index=failed_order_index,
    )
    return True


async def fail_task_after_error(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    error: BaseException,
) -> None:
    """
    Раздел 17.3: падение Celery-задачи сессии не оставляет `running` —
    записи хода закрываются (`close_turn_after_error`), задача переводится
    в `failed` с точкой перезапуска (раздел 17.5).
    """
    await close_turn_after_error(db_session, task_id=task_id, error=error)
    await fail_task_from_current_status(
        db_session,
        task_id=task_id,
        failed_order_index=await first_unfinished_order_index(db_session, task_id),
    )


async def close_turn_after_error(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    error: BaseException,
) -> None:
    """
    Незавершённые записи `node_logs` закрываются как `failed`, ошибка
    пишется в `app_logs`. Ручной запрос, на котором упала сессия, тоже
    закрывается: очередь берёт только `queued`, и `processing`-запрос
    (а с ним «выполняется» у промта библиотеки) иначе завис бы навсегда.
    """
    from services.disk_monitor import disk_error_message

    disk_error = disk_error_message(error)
    await db_session.rollback()
    now = datetime.now(UTC)
    await db_session.execute(
        sa.update(NodeLog)
        .where(NodeLog.task_id == task_id, NodeLog.status.in_(_UNFINISHED_NODE_LOG_STATUSES))
        .values(
            status=NodeLogStatus.FAILED,
            finished_at=now,
            error_message=disk_error
            or (
                str(TaskControlUnavailableError())
                if isinstance(
                    error, (TaskControlUnavailableError, RedisConnectionError, RedisTimeoutError)
                )
                else SESSION_ERROR_MESSAGE
            ),
        ),
    )
    await db_session.execute(
        sa.update(TaskManualRequestQueue)
        .where(
            TaskManualRequestQueue.task_id == task_id,
            TaskManualRequestQueue.status == ManualRequestStatus.PROCESSING,
        )
        .values(status=ManualRequestStatus.DONE, processed_at=now),
    )
    # Влитый, но не взятый агентом промт после падения хода возвращается в очередь.
    await db_session.execute(
        sa.update(TaskManualRequestQueue)
        .where(
            TaskManualRequestQueue.task_id == task_id,
            TaskManualRequestQueue.status == ManualRequestStatus.INJECTED,
        )
        .values(status=ManualRequestStatus.QUEUED),
    )
    await db_session.execute(
        sa.update(TaskLibraryPrompt)
        .where(
            TaskLibraryPrompt.task_id == task_id,
            TaskLibraryPrompt.last_run_status == LibraryPromptRunStatus.RUNNING,
        )
        .values(last_run_status=LibraryPromptRunStatus.FAILED, last_run_at=now),
    )
    db_session.add(
        AppLog(
            level=AppLogLevel.ERROR,
            source="session_worker",
            message=(
                f"Инфраструктурный сбой Tracker: {error}"
                if isinstance(
                    error, (TaskControlUnavailableError, RedisConnectionError, RedisTimeoutError)
                )
                else f"Сессия задачи завершилась с ошибкой: {error}"
            ),
            context={"task_id": str(task_id), "error_type": type(error).__name__},
            task_id=task_id,
        ),
    )
    await db_session.commit()


# Раздел 14.2 «Вернуть в новые»: только у задачи без живой сессии.
RESETTABLE_STATUSES = FINISHED_STATUSES


async def reset_task_run(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    to_status: TaskStatus = TaskStatus.NEW,
) -> Task:
    """
    Возвращает завершённую или упавшую задачу в статус до запуска (раздел
    14.1): пайплайн и состав нод снова можно менять, «Выполнить» или очередь
    пройдут пайплайн с начала в той же сессии. Точка перезапуска и автозапуск
    сбрасываются; `reset_at` отделяет новый прогон от прежних выполнений нод
    (`_current_run_filter`). Текущий LLM-аккаунт сбрасывается: первое
    обращение нового прогона уходит стартовому аккаунту (п. 1 раздела 19.7).
    """
    if to_status not in PRE_LAUNCH_STATUSES:
        raise ValidationError(f"Вернуть задачу можно только в статус до запуска, не в {to_status}")
    task = await db_session.get(Task, task_id, populate_existing=True)
    if task is None or task.status not in RESETTABLE_STATUSES:
        raise ConflictError("Вернуть в новые можно только завершённую или упавшую задачу")
    return await transition_task_status(
        db_session=db_session,
        task_id=task_id,
        from_status=task.status,
        to_status=to_status,
        extra_values={
            "last_failed_order_index": None,
            "auto_start_enabled": False,
            "reset_at": datetime.now(UTC),
            "manual_requests_closed": False,
            "current_llm_account_id": None,
            "claimed_order_index": None,
        },
    )
