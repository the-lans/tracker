"""Оркестратор пайплайна (раздел 11, 13 ТЗ).

Не меняет `tasks.status`/`tasks.last_failed_order_index` напрямую — раздел
14.3 консолидирует переходы статуса задачи в отдельный сервис
(``services/task_status.py``, этап 9 плана реализации). Здесь возвращается
только исход прогона (`PipelineRunOutcome`), которым пользуется вызывающий
код (будущая точка входа Celery-таска, владеющего сессией — архитектурное
решение А плана реализации).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

import sqlalchemy as sa
from claude_agent_sdk import ClaudeSDKError

from app_logging.config import get_logger
from clients.agent_types import AgentError
from db.models.enums import NodeLogStatus, NodeLogTriggerType, NodeType, TaskSessionEventKind
from db.models.logs import NodeLog
from db.models.pipelines import Node
from services.agent_prompts import RECOVERY_DATA_KEYS, recovery_notice
from services.failure_classification import is_transient_sdk_exception
from services.library_links import resolve_linked_execution
from services.limit_wait import LimitGate, check_limit_gate
from services.llm_account_choice import LlmLimitWaitError
from services.node_history import load_node_context_history
from services.node_runs import (
    SESSION_ERROR_MESSAGE,
    apply_node_outcome,
    mark_node_log_stopped,
    start_node_log,
)
from services.nodes.clear_context import ensure_clear_context_allowed
from services.nodes.dispatch import (
    NodeExecutionOutcome,
    execute_node,
    logged_prompt,
    record_sdk_failure,
    resolve_node_prompt_or_none,
    resolve_script_env_or_none,
    sent_prompt,
)
from services.plan_execution import PLAN_COMPLETE
from services.session_context import forget_task_session
from services.session_events import add_session_event
from services.session_heartbeat import require_session_owner
from services.system_settings import (
    ExecutionSettings,
    resolve_execution_settings,
    resolve_runner_image,
)
from services.task_control import (
    TaskControlCommand,
    TaskControlUnavailableError,
    read_task_control,
    run_stoppable,
)
from services.task_nodes import load_task_node_rows
from services.task_status import _current_run_filter, lock_task
from services.template_context import RenderedText

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from clients.agent_session import AgentSession as ClaudeCodeSession
    from db.models.pipelines import TaskNode
    from db.models.tasks import Task
    from services.plan_mode import ActiveNodeContext

_LOG_SOURCE = "pipeline_orchestrator"
logger = get_logger(_LOG_SOURCE)

# Переподключение сессии после падения процесса CLI (раздел 17.3): её
# передаёт владелец сессии — воркер задачи (правило 16 CLAUDE.md).
type SessionRecovery = Callable[[], Awaitable[None]]


def compute_retry_delay_seconds(attempt_number: int, base_delay_seconds: int) -> float:
    """Экспоненциальный рост от `retry_base_delay_seconds` (раздел 11.7)."""
    return float(base_delay_seconds * (2 ** (attempt_number - 1)))


def _remember_session_id(task: Task, claude_session: ClaudeCodeSession) -> None:
    """Раздел 6.1: `session_id` сохраняется сразу после создания сессии —
    по нему перезапуск после `failed` продолжает ту же сессию (resume).
    Коммитится вместе с итогом ноды."""
    if claude_session.session_id is not None and task.session_id != claude_session.session_id:
        task.session_id = claude_session.session_id
        logger.info("session_id_saved", task_id=str(task.id), session_id=task.session_id)


@dataclass(frozen=True, slots=True)
class NodeRunOutcome:
    node_log: NodeLog
    success: bool
    # Кнопка «Остановить» (раздел 14.2) — не сбой ноды: ретрая нет.
    stopped: bool = False


class CheckpointDecision(StrEnum):
    CONTINUE = "continue"
    STOP = "stop"
    FAIL = "fail"


# Вызывается перед каждой включённой нодой с её `order_index`: здесь
# владелец сессии обрабатывает очередь ручных запросов (раздел 7.3),
# паузу и остановку (раздел 14.2), конфликт ребейза (раздел 14).
type Checkpoint = Callable[[int], Awaitable[CheckpointDecision]]

# Вызывается после успешной ноды с отметкой «пауза после» (раздел 13.1):
# владелец сессии ставит задачу на паузу и ждёт «Продолжить» или «Остановить».
type PausePoint = Callable[[], Awaitable[CheckpointDecision]]


@dataclass(frozen=True, slots=True)
class StopGuard:
    """Позволяет прервать идущую ноду командой `stop` (раздел 14.2)."""

    redis_client: Redis
    task_id: uuid.UUID

    async def is_stop_requested(self) -> bool:
        command = await read_task_control(self.redis_client, self.task_id)
        return command in (TaskControlCommand.STOP, TaskControlCommand.INTERRUPT)


async def run_node_execution(
    *,
    execution: Awaitable[NodeExecutionOutcome],
    db_session: AsyncSession,
    node_log: NodeLog,
    node_type: NodeType | None,
    claude_session: ClaudeCodeSession,
    stop_guard: StopGuard | None,
    is_stop_requested: Callable[[], Awaitable[bool]] | None = None,
) -> NodeExecutionOutcome | None:
    """
    `None` — выполнение остановлено пользователем.

    Для LLM-нод прерывается ход сессии; script-ноде достаточно отмены
    корутины — контейнер останавливает `run_script_node`.
    """
    if stop_guard is None:
        return await execution

    async def abort() -> None:
        if node_type is not NodeType.SCRIPT:
            await claude_session.abort_turn()

    try:
        return await run_stoppable(
            execution,
            redis_client=stop_guard.redis_client,
            task_id=stop_guard.task_id,
            is_stop_requested=is_stop_requested or stop_guard.is_stop_requested,
            on_stop=abort,
        )
    except TaskControlUnavailableError as exc:
        # Сохранить полученное до отката общего обработчика ошибки сессии.
        await db_session.refresh(node_log)
        apply_node_outcome(
            node_log,
            NodeExecutionOutcome(
                success=False,
                llm_output_text=(
                    claude_session.take_partial_turn_text()
                    if node_type is not NodeType.SCRIPT
                    else None
                ),
                route=claude_session.turn_route if node_type is not NodeType.SCRIPT else None,
                error_message=str(exc),
            ),
            claude_session=claude_session,
        )
        await db_session.commit()
        raise


async def _previous_node_attempt(
    db_session: AsyncSession,
    *,
    task: Task,
    node: Node,
) -> NodeLog | None:
    return await db_session.scalar(
        sa.select(NodeLog)
        .where(
            NodeLog.task_id == task.id,
            NodeLog.node_id == node.id,
            NodeLog.trigger_type == NodeLogTriggerType.PIPELINE,
            *await _current_run_filter(db_session, task.id),
        )
        .order_by(NodeLog.started_at.desc().nulls_last(), NodeLog.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def run_pipeline_node_with_retry(
    db_session: AsyncSession,
    *,
    task: Task,
    node: Node,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    active_node_context: ActiveNodeContext | None = None,
    stop_guard: StopGuard | None = None,
    recover_session: SessionRecovery | None = None,
    limit_gate: LimitGate | None = None,
    first_attempt: int = 1,
) -> NodeRunOutcome:
    """Одна нода пайплайна, с retry (раздел 11.7).

    Каждая попытка — ОТДЕЛЬНАЯ запись `node_logs` (раздел 13.4: "история
    не перезаписывается"), а не обновление одной и той же строки.
    Script-ноды пересоздают контейнер с нуля на каждой попытке (уже так,
    поскольку `execute_script_node` каждый раз запускает новый контейнер);
    `plain_prompt`/`slash_command` переиспользуют ту же активную сессию
    (`claude_session` — один и тот же объект на все попытки).

    ``active_node_context`` — мост к callback'у разрешений SDK
    (`services/plan_mode.py`), нужен только для `plan_prompt`: выставляется
    ПЕРЕД отправкой промта, чтобы callback знал, какую запись `node_logs`
    обновлять при вызове `ExitPlanMode`/`AskUserQuestion`.

    ``limit_gate`` — ворота лимита (раздел 19.7) перед каждой попыткой
    хода модели: все аккаунты на пороге — `LlmLimitWaitError` до записи
    `node_logs`, воркер уводит задачу в `awaiting_limit`. ``first_attempt`` —
    с какой попытки продолжить нода, ждавшая сброса лимита.
    """
    settings = await resolve_execution_settings(db_session)
    attempt = first_attempt
    while True:
        previous = await _previous_node_attempt(db_session, task=task, node=node)
        resuming_plan = (
            node.node_type is NodeType.PLAN_PROMPT
            and previous is not None
            and previous.plan_execution is not None
            and bool(previous.plan_execution.get("plan"))
            and previous.plan_execution.get("phase") != PLAN_COMPLETE
        )
        gate_type = NodeType.PLAIN_PROMPT if resuming_plan else node.node_type
        try:
            await check_limit_gate(limit_gate, node_type=gate_type)
        except LlmLimitWaitError as wait:
            raise LlmLimitWaitError(wait.until, attempt=attempt) from None
        await require_session_owner()
        node_log, outcome = await _run_pipeline_attempt(
            db_session,
            task=task,
            node=node,
            attempt=attempt,
            previous=previous,
            settings=settings,
            claude_session=claude_session,
            repos_path=repos_path,
            active_node_context=active_node_context,
            stop_guard=stop_guard,
        )
        if outcome is not None and outcome.limit_wait_until is not None:
            raise LlmLimitWaitError(outcome.limit_wait_until, attempt=attempt)
        if outcome is None:
            logger.info("node_stopped_by_user", node_id=str(node.id), attempt=attempt)
            return NodeRunOutcome(node_log=node_log, success=False, stopped=True)
        final = await _final_attempt_outcome(
            node_log=node_log,
            outcome=outcome,
            node=node,
            attempt=attempt,
            stop_guard=stop_guard,
            can_recover_session=recover_session is not None,
            max_retries=settings.max_retries,
        )
        if final is not None:
            return final
        await _prepare_retry(
            outcome,
            node=node,
            attempt=attempt,
            recover_session=recover_session,
            retry_base_delay_seconds=settings.retry_base_delay_seconds,
        )
        attempt += 1


async def _run_pipeline_attempt(
    db_session: AsyncSession,
    *,
    task: Task,
    node: Node,
    attempt: int,
    previous: NodeLog | None,
    settings: ExecutionSettings,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    active_node_context: ActiveNodeContext | None,
    stop_guard: StopGuard | None,
) -> tuple[NodeLog, NodeExecutionOutcome | None]:
    """
    Одна попытка — своя запись `node_logs`, итог зафиксирован в БД;
    ``None`` вместо итога — остановка пользователем.
    """
    history = await load_node_context_history(db_session, task)
    # Раздел 7.6: нода со ссылкой выполняет текущую версию промта библиотеки.
    linked = await resolve_linked_execution(db_session, node, task=task)
    prompt = await resolve_node_prompt_or_none(
        db_session,
        node=linked.node,
        task=task,
        history=history,
        arguments=linked.arguments,
    )
    # Переносим только данные восстановления, без id и состояния старого диалога.
    recovery_data = {
        key: value
        for key, value in {
            **((previous.plan_execution or {}) if previous else {}),
            **((previous.decision_checkpoint or {}) if previous else {}),
        }.items()
        if key in RECOVERY_DATA_KEYS
    }
    notice = recovery_notice(recovery_data, resolve=claude_session.prompt_text)
    if previous is not None and previous.status is not NodeLogStatus.SUCCESS:
        if isinstance(notice, str) and prompt is not None:
            prompt = RenderedText(
                text=f"{prompt.text}\n\n{notice}", display=f"{prompt.display}\n\n{notice}"
            )
    plan_execution = None
    if (
        node.node_type is NodeType.PLAN_PROMPT
        and previous is not None
        and previous.plan_execution
        and previous.plan_execution.get("phase") != PLAN_COMPLETE
    ):
        plan_execution = {**previous.plan_execution, **recovery_data}
        if isinstance(notice, str):
            plan_execution["recovery_notice"] = notice
    node_log = await start_node_log(
        db_session,
        NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            attempt_number=attempt,
            rendered_prompt=logged_prompt(node, prompt),
            command_revision=linked.revision,
            plan_execution=plan_execution,
            decision_checkpoint=recovery_data or None,
        ),
    )
    if active_node_context is not None:
        active_node_context.activate(
            node_log_id=node_log.id,
            task_id=task.id,
            # Раздел 9.1: пока план не принят, изменения запрещены.
            plan_mode=node.node_type is NodeType.PLAN_PROMPT,
        )

    outcome = await _run_attempt(
        run_node_execution(
            execution=execute_node(
                linked.node,
                prompt=sent_prompt(prompt),
                claude_session=claude_session,
                repos_path=repos_path,
                timeout_seconds=settings.timeout_seconds,
                db_session=db_session,
                node_log_id=node_log.id,
                active_node_context=active_node_context,
                runner_image=await resolve_runner_image(db_session, linked.node),
                script_env=linked.script_env(
                    await resolve_script_env_or_none(db_session, node=node, task=task),
                ),
                script_args=linked.script_args,
            ),
            node_type=node.node_type,
            claude_session=claude_session,
            stop_guard=stop_guard,
            db_session=db_session,
            node_log=node_log,
        ),
        node_id=node.id,
        claude_session=claude_session,
    )

    _remember_session_id(task, claude_session)
    if outcome is None:
        await db_session.refresh(node_log)
        mark_node_log_stopped(node_log, node_type=node.node_type, claude_session=claude_session)
        await db_session.commit()
        return node_log, None
    await db_session.refresh(node_log)
    apply_node_outcome(node_log, outcome, claude_session=claude_session)
    await db_session.commit()
    await record_sdk_failure(outcome, task_id=task.id, node_id=node.id, source=_LOG_SOURCE)
    return node_log, outcome


async def _final_attempt_outcome(
    *,
    node_log: NodeLog,
    outcome: NodeExecutionOutcome,
    node: Node,
    attempt: int,
    stop_guard: StopGuard | None,
    can_recover_session: bool,
    max_retries: int,
) -> NodeRunOutcome | None:
    """Итог ноды после попытки; ``None`` — попытку нужно повторить."""
    if outcome.success:
        logger.info("node_succeeded", node_id=str(node.id), attempt=attempt)
        return NodeRunOutcome(node_log=node_log, success=True)

    if not outcome.is_transient or (outcome.session_lost and not can_recover_session):
        # Раздел 17.3: постоянный сбой повтором не лечится — задача
        # сразу уходит в `failed` с уведомлением автора.
        logger.warning(
            "node_failed_permanent",
            node_id=str(node.id),
            attempt=attempt,
            error=outcome.error_message,
        )
        return NodeRunOutcome(node_log=node_log, success=False)

    if attempt >= max_retries:
        logger.warning(
            "node_failed_exhausted_retries",
            node_id=str(node.id),
            attempts=attempt,
            error=outcome.error_message,
        )
        return NodeRunOutcome(node_log=node_log, success=False)

    if stop_guard is not None and await stop_guard.is_stop_requested():
        # Остановка, пришедшая вместе со сбоем, — повторять ноду незачем.
        return NodeRunOutcome(node_log=node_log, success=False, stopped=True)
    return None


async def _prepare_retry(
    outcome: NodeExecutionOutcome,
    *,
    node: Node,
    attempt: int,
    recover_session: SessionRecovery | None,
    retry_base_delay_seconds: int,
) -> None:
    """Пауза перед повтором (раздел 11.7) и переподключение упавшей сессии."""
    delay = compute_retry_delay_seconds(attempt, retry_base_delay_seconds)
    logger.warning(
        "node_retry_scheduled",
        node_id=str(node.id),
        attempt=attempt,
        delay_seconds=delay,
        error=outcome.error_message,
    )
    await asyncio.sleep(delay)
    if outcome.session_lost and recover_session is not None:
        # Сбой переподключения уходит выше: воркер переведёт задачу в
        # `failed` (`services/task_status.py::fail_task_after_error`).
        await recover_session()
        logger.info("session_recovered_for_retry", node_id=str(node.id), attempt=attempt)


async def _run_attempt(
    execution: Awaitable[NodeExecutionOutcome | None],
    *,
    node_id: uuid.UUID,
    claude_session: ClaudeCodeSession,
) -> NodeExecutionOutcome | None:
    """
    Исключение SDK посреди хода — неуспешная попытка, а не падение прогона;
    полученная до сбоя часть ответа сохраняется (раздел 6.4).
    """
    try:
        return await execution
    except (ClaudeSDKError, AgentError) as exc:
        logger.exception("node_session_failed", node_id=str(node_id))
        return NodeExecutionOutcome(
            success=False,
            llm_output_text=claude_session.take_partial_turn_text(),
            error_message=SESSION_ERROR_MESSAGE,
            error_details=f"Сбой сессии агента: {exc}",
            is_transient=is_transient_sdk_exception(exc),
            session_lost=True,
        )


@dataclass(frozen=True, slots=True)
class PipelineRunOutcome:
    completed: bool
    failed_order_index: int | None = None
    # Раздел 11.5: clear_context обрывает текущую сессию — продолжение
    # пайплайна требует новой сессии, что вне ответственности этого модуля
    # (владение сессией — Celery-таск, архитектурное решение А плана).
    # Вызывающий код обязан переподключиться и вызвать run_pipeline снова
    # с ``start_after_order_index=context_cleared_at_order_index``.
    context_cleared_at_order_index: int | None = None
    # Остановка пользователем (раздел 14.2): ``failed_order_index`` —
    # нода, с которой продолжит «Перезапустить с текущей ноды».
    stopped: bool = False


def _next_node(
    rows: list[tuple[TaskNode, Node]],
    *,
    start_after_order_index: int | None,
    processed: set[uuid.UUID],
) -> tuple[TaskNode, Node] | None:
    """
    Следующая нода после точки продолжения, которую прогон ещё не брал;
    отключённые пропускаются без записи `node_logs` (раздел 13.3). Ноды
    ищутся по записи `task_nodes`, а не по позиции: вставка и отключение ещё
    не начатых нод запущенной задачи сдвигают позиции (раздел 13.2).
    """
    for task_node, node in rows:
        if task_node.id in processed:
            continue
        if start_after_order_index is not None and task_node.order_index <= start_after_order_index:
            continue
        if not task_node.is_enabled:
            continue
        return task_node, node
    return None


async def _claim_node(
    db_session: AsyncSession,
    *,
    task: Task,
    selected: TaskNode,
    start_after_order_index: int | None,
    processed: set[uuid.UUID],
) -> tuple[TaskNode, Node] | None:
    """
    Раздел 13.2: нода занимается под блокировкой строки задачи — той же, под которой
    API меняет состав. Либо правка успела раньше и видна при перечитывании (нода
    отключена или заменена), либо нода уже отмечена в `tasks.claimed_order_index` и
    API её не тронет, пока не появится запись `node_logs`. Возвращает ноду к запуску:
    ту же, другую (состав изменился) или `None`, если нод не осталось.
    """
    await lock_task(db_session, task.id)
    current = _next_node(
        await load_task_node_rows(db_session, task.id, refresh=True),
        start_after_order_index=start_after_order_index,
        processed=processed,
    )
    if current is not None and current[0].id == selected.id:
        task.claimed_order_index = selected.order_index
    await db_session.commit()
    return current


async def _should_pause_after(db_session: AsyncSession, task_node: TaskNode) -> bool:
    """Отметку могли поставить, пока нода выполнялась (раздел 13.2), — она перечитывается."""
    await db_session.refresh(task_node, ["pause_after"])
    return task_node.pause_after


async def _clear_session_context(
    db_session: AsyncSession,
    *,
    task: Task,
    node: Node,
    claude_session: ClaudeCodeSession,
) -> None:
    """
    Нода `clear_context` (раздел 11.5): сессия обрывается, новая начнётся с чистого листа.
    """
    await ensure_clear_context_allowed(db_session, task.id)
    await claude_session.disconnect()
    forget_task_session(task)
    now = datetime.now(UTC)
    add_session_event(
        db_session,
        task_id=task.id,
        kind=TaskSessionEventKind.CONTEXT_CLEARED,
        at=now,
    )
    # Успешная запись нужна инварианту перехода в `done` (раздел 17.5):
    # без неё пайплайн с clear_context никогда бы не завершился.
    db_session.add(
        NodeLog(
            task_id=task.id,
            node_id=node.id,
            trigger_type=NodeLogTriggerType.PIPELINE,
            status=NodeLogStatus.SUCCESS,
            started_at=now,
            finished_at=now,
        ),
    )
    await db_session.commit()


async def run_pipeline(
    db_session: AsyncSession,
    *,
    task: Task,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    start_after_order_index: int | None = None,
    active_node_context: ActiveNodeContext | None = None,
    checkpoint: Checkpoint | None = None,
    stop_guard: StopGuard | None = None,
    recover_session: SessionRecovery | None = None,
    pause_after_node: PausePoint | None = None,
    limit_gate: LimitGate | None = None,
    first_attempt: int = 1,
) -> PipelineRunOutcome:
    """Итерирует `task_nodes` в порядке `order_index` (раздел 13.3).

    Отключённые ноды (``is_enabled=false``) пропускаются без создания
    записи `node_logs`. ``start_after_order_index`` — для продолжения после
    `clear_context` или перезапуска с точки сбоя ("Перезапустить с текущей
    ноды", раздел 14.2): ноды с ``order_index <= start_after_order_index``
    уже имеют зафиксированную историю и повторно не выполняются.
    ``active_node_context``/``stop_guard``/``recover_session``/``limit_gate`` —
    см. `run_pipeline_node_with_retry`.
    ``first_attempt`` — попытка, с которой продолжает первая нода прогона
    после ожидания лимита.
    ``checkpoint`` вызывается перед каждой включённой нодой; `STOP`
    завершает прогон до её выполнения. ``pause_after_node`` — после успешной
    ноды с отметкой «пауза после»; `STOP` на этой паузе завершает прогон.
    """
    # Раздел 13.2: состав ещё не начатых нод меняют, пока задача идёт, поэтому
    # снимок перечитывается перед каждой нодой, а не один раз на весь прогон.
    processed: set[uuid.UUID] = set()
    while True:
        selected = _next_node(
            await load_task_node_rows(db_session, task.id, refresh=True),
            start_after_order_index=start_after_order_index,
            processed=processed,
        )
        if selected is None:
            break
        task_node, node = selected
        if checkpoint is not None:
            decision = await checkpoint(task_node.order_index)
            if decision is not CheckpointDecision.CONTINUE:
                logger.info("pipeline_stopped_at_checkpoint", order_index=task_node.order_index)
                return PipelineRunOutcome(
                    completed=False,
                    failed_order_index=task_node.order_index,
                    stopped=decision is CheckpointDecision.STOP,
                )
        claimed = await _claim_node(
            db_session,
            task=task,
            selected=task_node,
            start_after_order_index=start_after_order_index,
            processed=processed,
        )
        if claimed is None:
            break
        if claimed[0].id != task_node.id:
            continue
        task_node, node = claimed
        processed.add(task_node.id)

        await require_session_owner()
        if node.node_type is NodeType.CLEAR_CONTEXT:
            await _clear_session_context(
                db_session,
                task=task,
                node=node,
                claude_session=claude_session,
            )
            logger.info("session_context_cleared", order_index=task_node.order_index)
            return PipelineRunOutcome(
                completed=False,
                context_cleared_at_order_index=task_node.order_index,
            )

        outcome = await run_pipeline_node_with_retry(
            db_session,
            task=task,
            node=node,
            claude_session=claude_session,
            repos_path=repos_path,
            active_node_context=active_node_context,
            stop_guard=stop_guard,
            recover_session=recover_session,
            limit_gate=limit_gate,
            first_attempt=first_attempt,
        )
        first_attempt = 1
        if not outcome.success:
            resume_index = task_node.order_index
            if outcome.node_log.status is NodeLogStatus.SUCCESS:
                # Принятие уже записано, хотя CLI ещё завершал ход.
                resume_index += 1
            return PipelineRunOutcome(
                completed=False,
                failed_order_index=resume_index,
                stopped=outcome.stopped,
            )
        if pause_after_node is not None and await _should_pause_after(db_session, task_node):
            logger.info("pipeline_paused_after_node", order_index=task_node.order_index)
            decision = await pause_after_node()
            if decision is not CheckpointDecision.CONTINUE:
                # Раздел 13.2, 14.1: перезапуск продолжит сразу за этой нодой —
                # туда же можно вставить свой промт.
                return PipelineRunOutcome(
                    completed=False,
                    failed_order_index=task_node.order_index + 1,
                    stopped=decision is CheckpointDecision.STOP,
                )

    return PipelineRunOutcome(completed=True)
