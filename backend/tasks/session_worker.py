"""Celery-задача, владеющая `ClaudeSDKClient` на весь активный жизненный
цикл сессии задачи (раздел 6.1; архитектурное решение А плана реализации:
"один долгоживущий Celery-таск на сессию, не цепочка").

Это единственная точка входа, реально запускающая пайплайн задачи —
`services/pipeline_orchestrator.py` сам по себе не содержит цикла Celery,
только логику одного прогона по `task_nodes`.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import sqlalchemy as sa
from claude_agent_sdk import ClaudeSDKError
from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError

from app_logging.config import bind_task_context, get_logger
from clients.agent_session import AgentSession as ClaudeCodeSession
from clients.agent_types import AgentError
from clients.claude_agent import (
    ClaudeAgentClientProtocol,
    OfflineAgentClient,
    TrackerSdkClient,
    build_claude_agent_options,
)
from clients.cliproxy import open_cliproxy_client
from db.models.enums import (
    NodeLogStatus,
    NodeType,
    ParentSummaryStatus,
    RemoteControlStatus,
    TaskStatus,
)
from db.models.logs import NodeLog
from db.models.tasks import Task, TaskParentSummary, TaskRepository
from db.models.users import User
from db.session import async_session_factory
from prompts.catalog import PromptTexts, prompt_text
from services.account_router import TaskAccountRouter
from services.activity_stream import ActivityPublisher
from services.agent_handoff import handoff_context
from services.agent_prompts import load_prompt_texts
from services.child_rebase import apply_requested_rebases
from services.claude_config import (
    ensure_history_retention,
    history_retention_days,
    session_config_dir,
)
from services.container_monitor import DockerCommandError, stop_task_session_containers
from services.errors import ConflictError
from services.failure_continuation import pause_after_failure
from services.git_agent import GitPublicationGuard, build_git_tools
from services.go_cache import remove_go_cache, trim_go_cache
from services.knowledge_agent import build_knowledge_tools
from services.knowledge_sections import section_snapshot
from services.knowledge_views import knowledge_mounts
from services.limit_wait import LimitGate, check_limit_gate, enter_limit_wait, leave_limit_wait
from services.llm_account_choice import LlmLimitWaitError
from services.llm_routing import llm_session_token
from services.maintenance import maintenance_active, mark_session_recovered, work_admission
from services.manual_admission import close_manual_requests, ensure_manual_requests_drained
from services.manual_queue import process_manual_queue_once
from services.mcp_config import build_mcp_server_config
from services.output_stream import build_output_publisher
from services.parent_summary import (
    REASON_NO_SESSION,
    REASON_SUMMARY_FAILED,
    deliver_parent_summary,
    deny_all_tools,
    get_or_request_parent_summary,
    mark_parent_summary_unavailable,
    needs_parent_summary,
    summarize_parent_in_fork,
    wait_for_parent_summary,
)
from services.pipeline_orchestrator import (
    CheckpointDecision,
    PipelineRunOutcome,
    StopGuard,
    run_pipeline,
)
from services.plan_execution import PLAN_PLANNING, accept_plan_execution
from services.plan_mode import (
    ActiveNodeContext,
    advance_recovered_question,
    apply_plan_decision,
    build_can_use_tool_callback,
    parse_decision,
)
from services.prompt_injection import (
    PromptInjector,
    serve_injection_commands,
)
from services.rebase_resolution import has_unresolved_rebase_conflict, resolve_rebase_conflict
from services.redis_connection import redis_connection
from services.refining_chat import (
    chat_has_pending_requests,
    finish_chat,
    settle_chat_after_error,
    start_chat,
)
from services.remote_control import bridge_unavailable, record_bridge_status
from services.repository_mcp import repository_mcp_servers
from services.session_container import SESSION_CLI_PATH, build_session_cli_env
from services.session_events import record_new_session
from services.session_heartbeat import (
    SESSION_OWNER_WAIT_SECONDS,
    SessionAlreadyOwnedError,
    SessionOwnershipLostError,
    keep_session_heartbeat,
    require_session_owner,
)
from services.session_lifecycle import plan_session_start
from services.session_recovery_metrics import RecoveryOutcome, record_recovery
from services.system_settings import resolve_execution_settings
from services.task_artifacts import task_artifacts_dir
from services.task_control import (
    TaskControlCommand,
    clear_task_control,
    consume_bridge_reconnect,
    consume_task_control,
    read_task_control,
)
from services.task_launch import task_uses_llm
from services.task_signal import wait_for_task_signal
from services.task_status import (
    can_restore_between_nodes,
    can_restore_paused_session,
    fail_task_after_error,
    fail_task_from_current_status,
    first_unfinished_order_index,
    interrupted_pipeline_turn,
    pending_pipeline_plan,
    pending_pipeline_question,
    transition_task_status,
)
from services.task_workspace import (
    added_repositories_notice,
    clone_missing_repositories,
    prepare_task_workspace,
    push_task_workspace,
    resolve_repos_root,
    task_root,
)
from services.test_agent import build_test_tools
from services.test_runs import cancel_task_runs
from services.token_usage import UsageRecorder
from services.twg import session_environment
from tasks.async_runner import run_with_fresh_pool
from tasks.celery_app import celery_app, wake_task_dispatcher

if TYPE_CHECKING:
    from claude_agent_sdk.types import CanUseTool, McpServerConfig
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("tasks.session_worker")

_CONTINUATION_COUNTDOWN_SECONDS = 1
_PAUSED_RECOVERY_DELAY_SECONDS = 2
# Как часто отложенный на время обновления таск проверяет флаг обслуживания.
MAINTENANCE_RETRY_SECONDS = 30
# `failed` — «Перезапустить с текущей ноды» (раздел 14.2).
_CLAIMABLE_STATUSES = (TaskStatus.QUEUED, TaskStatus.FAILED)
# Продолжение после `clear_context`: пока сессия передавалась, периодическая
# задача могла поймать конфликт ребейза — его разберёт первая же точка
# проверки нового таска.
_CONTINUATION_STATUSES = (TaskStatus.IN_PROGRESS, TaskStatus.REBASE_CONFLICT)
# Пауза ждёт команды без ограничения по времени; таймаут лишь страхует от
# потерянного сигнала (опубликован до подписки).
_PAUSE_POLL_SECONDS = 30.0


async def _resolve_mcp_servers_for_task(
    db_session: AsyncSession,
    task: Task,
) -> dict[str, McpServerConfig]:
    """Раздел 10.5: MCP-серверы, доступные через шаблоны репозиториев задачи."""
    repository_ids = list(
        await db_session.scalars(
            sa.select(TaskRepository.repository_id).where(TaskRepository.task_id == task.id)
        )
    )
    servers = await repository_mcp_servers(db_session, repository_ids)
    return {server.name: build_mcp_server_config(server, task=task) for server in servers}


@celery_app.task(name="run_task_session")
def run_task_session(
    task_id: str,
    start_after_order_index: int | None = None,
    continuation: bool = False,
    chat_only: bool = False,
    queued_only: bool = False,
    limit_resume: bool = False,
) -> None:
    """``start_after_order_index`` — ноды с ``order_index`` не больше него
    не выполняются (продолжение после `clear_context`, перезапуск после
    `failed`). ``continuation`` — задача уже в `in_progress`: предыдущий
    таск передал сессию этому после `clear_context` (раздел 11.5).
    ``chat_only`` — чат в «Уточняется» (раздел 14.4): только ручные запросы,
    без пайплайна и без смены статуса. ``queued_only`` — повторяемая доставка
    воркера очереди: разрешён захват только из `queued`, без перезапуска `failed`.
    ``limit_resume`` — продолжение после сброса лимита (раздел 19.7): задача
    из `awaiting_limit` возвращается в прежний статус и продолжает с той же
    ноды в той же сессии."""
    run_with_fresh_pool(
        _run_task_session_async(
            uuid.UUID(task_id),
            start_after_order_index=start_after_order_index,
            continuation=continuation,
            chat_only=chat_only,
            queued_only=queued_only,
            limit_resume=limit_resume,
        ),
    )


@celery_app.task(name="continue_failed_task", queue="sessions")
def continue_failed_task(task_id: str, expected_failure_at: str | None) -> None:
    run_with_fresh_pool(_continue_failed_task(uuid.UUID(task_id), expected_failure_at))


async def _continue_failed_task(task_id: uuid.UUID, expected_failure_at: str | None) -> None:
    with bind_task_context(task_id):
        async with async_session_factory() as db_session, redis_connection() as redis_client:
            task = await db_session.get(Task, task_id)
            if task is None or task.status is not TaskStatus.FAILED:
                return
            if await maintenance_active(redis_client):
                continue_failed_task.apply_async(
                    args=[str(task_id), expected_failure_at],
                    countdown=MAINTENANCE_RETRY_SECONDS,
                )
                return
            try:
                async with keep_session_heartbeat(
                    redis_client,
                    task_id,
                    acquire_timeout=SESSION_OWNER_WAIT_SECONDS,
                ):
                    task = await db_session.get(Task, task_id, populate_existing=True)
                    if task is None or task.status is not TaskStatus.FAILED:
                        return
                    failure_at = (
                        task.finished_at.isoformat() if task.finished_at is not None else None
                    )
                    if failure_at != expected_failure_at:
                        return
                    await clear_task_control(redis_client, task_id)
                    task = await pause_after_failure(
                        db_session,
                        task_id=task_id,
                        expected_failure_at=expected_failure_at,
                    )
                    if task is not None:
                        await _restore_paused_session(
                            db_session,
                            task=task,
                            redis_client=redis_client,
                        )
            except SessionAlreadyOwnedError:
                continue_failed_task.apply_async(
                    args=[str(task_id), expected_failure_at],
                    countdown=MAINTENANCE_RETRY_SECONDS,
                )


@celery_app.task(name="restore_paused_task", queue="sessions")
def restore_paused_task(task_id: str) -> None:
    run_with_fresh_pool(_restore_paused_task(uuid.UUID(task_id)))


async def _restore_paused_task(task_id: uuid.UUID) -> None:
    with bind_task_context(task_id):
        async with async_session_factory() as db_session, redis_connection() as redis_client:
            if await maintenance_active(redis_client):
                return
            try:
                async with keep_session_heartbeat(redis_client, task_id, acquire_timeout=0):
                    task = await db_session.get(Task, task_id, populate_existing=True)
                    if task is None:
                        return
                    if await can_restore_paused_session(db_session, task):
                        await _restore_paused_session(
                            db_session, task=task, redis_client=redis_client
                        )
                    elif (plan := await pending_pipeline_plan(db_session, task)) is not None:
                        await _restore_plan_review(
                            db_session, task=task, plan=plan, redis_client=redis_client
                        )
                    elif (
                        question := await pending_pipeline_question(db_session, task)
                    ) is not None:
                        await _restore_question(
                            db_session, task=task, log=question, redis_client=redis_client
                        )
                    elif (turn := await interrupted_pipeline_turn(db_session, task)) is not None:
                        await _pause_interrupted_turn(
                            db_session, task=task, log=turn, redis_client=redis_client
                        )
                    elif await can_restore_between_nodes(db_session, task):
                        await transition_task_status(
                            db_session=db_session,
                            task_id=task.id,
                            from_status=TaskStatus.IN_PROGRESS,
                            to_status=TaskStatus.PAUSED,
                        )
                        await db_session.refresh(task)
                        await _restore_paused_session(
                            db_session, task=task, redis_client=redis_client
                        )
            except SessionAlreadyOwnedError:
                logger.info("task_session_already_owned", task_id=str(task_id))


async def _pause_interrupted_turn(
    db_session: AsyncSession, *, task: Task, log: NodeLog, redis_client: Redis
) -> None:
    try:
        await stop_task_session_containers(task.id, task_code=task.code)
    except (TimeoutError, DockerCommandError, OSError):
        logger.warning("interrupted_turn_recovery_deferred", task_id=str(task.id))
        return

    await require_session_owner()
    log.status = NodeLogStatus.STOPPED
    log.finished_at = datetime.now(UTC)
    log.error_message = (
        "Воркер перезапустился во время выполнения. Результат действий неизвестен. "
        "Проверьте результаты шага перед командой «Продолжить»."
    )
    await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.IN_PROGRESS,
        to_status=TaskStatus.PAUSED,
    )
    await db_session.refresh(task)
    await _restore_paused_session(db_session, task=task, redis_client=redis_client)


async def _restore_question(
    db_session: AsyncSession, *, task: Task, log: NodeLog, redis_client: Redis
) -> None:
    try:
        await stop_task_session_containers(task.id)
    except (TimeoutError, DockerCommandError, OSError):
        logger.warning("question_recovery_deferred", task_id=str(task.id))
        return

    await mark_session_recovered(redis_client, task.id)
    while True:
        await require_session_owner()
        await db_session.refresh(log)
        if log.user_input_text is not None:
            answers = await advance_recovered_question(db_session, log, log.user_input_text)
            if answers is not None:
                break
            continue
        await db_session.commit()
        await wait_for_task_signal(redis_client, task.id, timeout=_PAUSE_POLL_SECONDS)

    log.user_input_text = answers
    log.decision_checkpoint = {
        **(log.decision_checkpoint or {}),
        "recovery_notice": prompt_text("message.recovered_answers").format(answers=answers),
        "recovery_prompt": {"key": "message.recovered_answers", "values": {"answers": answers}},
    }
    log.status = NodeLogStatus.STOPPED
    log.finished_at = datetime.now(UTC)
    await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.AWAITING_INPUT,
        to_status=TaskStatus.PAUSED,
    )
    await db_session.refresh(task)
    start_after = await first_unfinished_order_index(db_session, task.id) - 1
    await _run_owned_session(
        db_session,
        task=task,
        redis_client=redis_client,
        start_after_order_index=start_after,
        continuation=True,
        resume_paused=True,
    )


async def _restore_plan_review(
    db_session: AsyncSession, *, task: Task, plan: NodeLog, redis_client: Redis
) -> None:
    try:
        await stop_task_session_containers(task.id)
    except (TimeoutError, DockerCommandError, OSError):
        logger.warning("plan_review_recovery_deferred", task_id=str(task.id))
        return

    await mark_session_recovered(redis_client, task.id)
    while True:
        await db_session.refresh(plan)
        if plan.user_input_text is not None:
            break
        await db_session.commit()
        await wait_for_task_signal(redis_client, task.id, timeout=_PAUSE_POLL_SECONDS)

    await require_session_owner()
    option, feedback = parse_decision(plan.user_input_text)
    try:
        decision = apply_plan_decision(option, feedback_text=feedback)
    except ValueError:
        logger.warning("restored_plan_decision_invalid", task_id=str(task.id))
        decision = None
    if decision is None:
        await fail_task_after_error(
            db_session,
            task_id=task.id,
            error=ValueError("Некорректное решение по плану"),
        )
        return

    recovery_notice = None
    if not decision.allow:
        recovery_notice = prompt_text(
            "message.revise_recovered_plan",
        ).format(plan=plan.pending_plan_text, feedback=decision.feedback_text or "Без комментария")
        plan.decision_checkpoint = {
            **(plan.decision_checkpoint or {}),
            "recovery_notice": recovery_notice,
            "recovery_prompt": {
                "key": "message.revise_recovered_plan",
                "values": {
                    "plan": str(plan.pending_plan_text),
                    "feedback": decision.feedback_text or "Без комментария",
                },
            },
        }
    plan.status = NodeLogStatus.SUCCESS if decision.allow else NodeLogStatus.STOPPED
    plan.finished_at = datetime.now(UTC)
    if decision.allow and decision.updated_permission_mode is not None:
        if plan.plan_execution is None:
            plan.plan_execution = {"phase": PLAN_PLANNING}
        accept_plan_execution(plan, mode=decision.updated_permission_mode)
    permission_update: dict[str, object] | None = (
        {"current_permission_mode": decision.updated_permission_mode} if decision.allow else None
    )
    await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=TaskStatus.PLAN_REVIEW,
        to_status=TaskStatus.IN_PROGRESS,
        extra_values=permission_update,
    )
    await db_session.refresh(task)
    start_after = await first_unfinished_order_index(db_session, task.id) - 1
    await _run_owned_session(
        db_session,
        task=task,
        redis_client=redis_client,
        start_after_order_index=start_after,
        continuation=True,
    )


async def _restore_paused_session(
    db_session: AsyncSession, *, task: Task, redis_client: Redis
) -> None:
    clock = asyncio.get_running_loop()
    started_at = clock.time()
    task_id = str(task.id)
    ready = False

    async def record(outcome: RecoveryOutcome) -> None:
        duration_ms = round((clock.time() - started_at) * 1000)
        logger.info(
            "paused_session_recovery_result",
            task_id=task_id,
            outcome=outcome,
            duration_ms=duration_ms,
        )

        await record_recovery(redis_client, outcome, duration_ms)

    async def mark_ready() -> None:
        nonlocal ready
        ready = True
        await record("ready")
        await mark_session_recovered(redis_client, task.id)

    outcome: RecoveryOutcome = "not_ready"
    try:
        try:
            await stop_task_session_containers(task.id)
        except TimeoutError:
            outcome = "docker_timeout"
            return
        except (DockerCommandError, OSError):
            outcome = "docker_error"
            return
        from services.manual_queue import clear_recovered_manual_queue_lock

        await clear_recovered_manual_queue_lock(db_session, redis_client, task.id)
        start_after = await first_unfinished_order_index(db_session, task.id) - 1
        await _run_owned_session(
            db_session,
            task=task,
            redis_client=redis_client,
            start_after_order_index=start_after,
            continuation=True,
            resume_paused=True,
            on_paused_ready=mark_ready,
        )
    finally:
        if not ready:
            await record(outcome)


async def _claim_task(
    db_session: AsyncSession,
    task: Task,
    *,
    continuation: bool,
    queued_only: bool = False,
) -> bool:
    """Переводит задачу в `in_progress`; False — задачу уже взял другой таск.

    Compare-and-swap (раздел 17.4) делает повторную доставку Celery-задачи
    и двойной клик «Перезапустить» безопасными: второй таск проигрывает
    переход и завершается без побочных эффектов (раздел 17.4, идемпотентность).
    """
    if queued_only and task.status is not TaskStatus.QUEUED:
        return False
    if continuation:
        return task.status in _CONTINUATION_STATUSES
    if task.status not in _CLAIMABLE_STATUSES:
        logger.info("task_not_claimable", task_id=str(task.id), status=task.status)
        return False
    try:
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=task.status,
            to_status=TaskStatus.IN_PROGRESS,
            extra_values={"manual_requests_closed": False},
        )
    except ConflictError:
        logger.info("task_already_claimed", task_id=str(task.id))
        return False
    await db_session.refresh(task)
    return True


@dataclass(slots=True)
class _SessionControl:
    """Всё, что воркер делает между нодами, пока владеет сессией.

    Порядок в точке проверки (`checkpoint`): конфликт ребейза (раздел 14),
    затем очередь ручных запросов FIFO (раздел 7.3 — «прежде, чем
    переходить к следующей ноде»), затем команды пользователя (раздел 14.2).
    """

    db_session: AsyncSession
    task: Task
    claude_session: ClaudeCodeSession
    workspace: Path
    redis_client: Redis
    active_node_context: ActiveNodeContext
    # Новый процесс CLI с флагом `--remote-control` (раздел 6.5), продолжающий
    # сессию с данным `session_id`; `None` — первого хода ещё не было.
    bridge_client_factory: Callable[[str | None], ClaudeAgentClientProtocol]
    # Новый процесс CLI с прежними флагами — после падения процесса посреди
    # ноды (раздел 17.3: временный сбой повторяется в той же сессии).
    recovery_client_factory: Callable[[str], ClaudeAgentClientProtocol]
    # Раздел 3.1: без LLM-аккаунта процесса Claude Code нет вовсе.
    has_llm: bool = True
    # Раздел 19.7: ворота лимита перед ходом; None — задача без LLM.
    limit_gate: LimitGate | None = None
    # Продолжение после сброса лимита задачи, ждавшей на паузе: сначала — пауза.
    resume_paused: bool = False
    on_paused_ready: Callable[[], Awaitable[None]] | None = None
    # Продолжение после сброса лимита: попытка, с которой продолжает первая нода.
    first_attempt: int = 1
    refresh_prompts: Callable[[], Awaitable[None]] | None = None

    async def recover_session(self) -> None:
        session_id = self.claude_session.session_id or self.task.session_id
        if session_id is None:
            message = "Процесс CLI упал до первого ответа — продолжать нечего"
            raise RuntimeError(message)
        if self.refresh_prompts is not None:
            await self.refresh_prompts()
        await self.claude_session.replace_client(self.recovery_client_factory(session_id))

    async def process_manual_queue(self) -> None:
        await process_manual_queue_once(
            self.db_session,
            task=self.task,
            claude_session=self.claude_session,
            repos_path=self.workspace,
            redis_client=self.redis_client,
            active_node_context=self.active_node_context,
            limit_gate=self.limit_gate,
        )

    async def resolve_rebase_conflict_if_any(self, *, resume_status: TaskStatus) -> bool:
        """
        `False` — агент не справился, задачу надо переводить в `failed`.

        Сначала — ребейзы, запрошенные после слияния ветки родителя
        (`services/child_rebase.py`): они могут и создать конфликт. Конфликт
        узнаётся и по статусу, и по признаку в `task_repositories`: после
        неудачной автообработки и перезапуска из `failed` статус уже
        `in_progress`, а ветка всё ещё не перебазирована.
        """
        await self.db_session.refresh(self.task)
        await apply_requested_rebases(self.db_session, task=self.task, workspace=self.workspace)
        await self.db_session.refresh(self.task)
        in_conflict_status = self.task.status is TaskStatus.REBASE_CONFLICT
        if not in_conflict_status and not await has_unresolved_rebase_conflict(
            self.db_session,
            self.task,
        ):
            return True
        if not self.has_llm:
            # Конфликт разбирает агент (раздел 14) — без LLM-аккаунта некому.
            logger.info("rebase_conflict_without_llm", task_id=str(self.task.id))
            return False
        await check_limit_gate(self.limit_gate, node_type=NodeType.PLAIN_PROMPT)
        logger.info("rebase_conflict_resolution_started", task_id=str(self.task.id))
        if not await resolve_rebase_conflict(
            self.db_session,
            task=self.task,
            claude_session=self.claude_session,
            workspace=self.workspace,
            active_node_context=self.active_node_context,
        ):
            return False
        if not in_conflict_status:
            return True
        await transition_task_status(
            db_session=self.db_session,
            task_id=self.task.id,
            from_status=TaskStatus.REBASE_CONFLICT,
            to_status=TaskStatus.IN_PROGRESS,
        )
        if resume_status is TaskStatus.PAUSED:
            await transition_task_status(
                db_session=self.db_session,
                task_id=self.task.id,
                from_status=TaskStatus.IN_PROGRESS,
                to_status=TaskStatus.PAUSED,
            )
        await self.db_session.refresh(self.task)
        return True

    async def reconnect_bridge_if_requested(self) -> None:
        """
        Раздел 6.5 «Переподключить удалённую сессию» — новая попытка поднять
        мост: процесс CLI пересоздаётся с `--remote-control`, продолжая ту же
        сессию. Только между ходами — идущий ход не прерывается. Восстановление
        моста не гарантировано (решение №1 плана): статус лишь best-effort.
        """
        if not await consume_bridge_reconnect(self.redis_client, self.task.id):
            return
        await self.db_session.refresh(self.task)
        if bridge_unavailable(self.task):
            logger.info("bridge_reconnect_skipped_unavailable", task_id=str(self.task.id))
            return
        session_id = self.claude_session.session_id or self.task.session_id
        status = RemoteControlStatus.DISCONNECTED
        if not self.has_llm:
            logger.info("bridge_reconnect_skipped_no_session", task_id=str(self.task.id))
        else:
            try:
                if self.refresh_prompts is not None:
                    await self.refresh_prompts()
                await self.claude_session.replace_client(self.bridge_client_factory(session_id))
                status = RemoteControlStatus.CONNECTED
            except (ClaudeSDKError, AgentError):
                logger.exception("bridge_reconnect_failed", task_id=str(self.task.id))
        await record_bridge_status(self.db_session, task=self.task, status=status)

    async def clone_added_repositories(self) -> None:
        """
        Раздел 3.2: репозиторий, добавленный к задаче во время прогона,
        клонируется до следующей ноды; агент узнаёт о нём из служебной строки
        следующего хода. Сбой клона прогон не останавливает.
        """
        cloned = await clone_missing_repositories(
            self.db_session,
            task=self.task,
            repos_root=resolve_repos_root(),
            tolerate_errors=True,
        )
        self.claude_session.add_notice(added_repositories_notice(self.workspace, cloned))

    async def _serve_between_nodes(
        self, *, status: TaskStatus
    ) -> TaskControlCommand | CheckpointDecision | None:
        """
        Работа между нодами (правило 16): мост, добавленные репозитории,
        ребейз, ручные запросы — и команда управления после них.
        На паузе ребейз откладывается до «Продолжить», чтобы промптом можно
        было исправить конфликт. При выполнении неразобранный конфликт — сбой.
        """
        await require_session_owner()
        if status is TaskStatus.PAUSED:
            # Выполнение уже приостановлено: interrupt подтверждён паузой.
            # Только владелец сессии снимает его до ручных промптов (RR-21995).
            # CAS не удалит более новую команду завершения STOP.
            await consume_task_control(
                self.redis_client, self.task.id, TaskControlCommand.INTERRUPT
            )
        async with work_admission(wait=True) if status is TaskStatus.PAUSED else nullcontext():
            await self.reconnect_bridge_if_requested()
            await self.clone_added_repositories()
            if status is not TaskStatus.PAUSED and not await self.resolve_rebase_conflict_if_any(
                resume_status=status,
            ):
                return CheckpointDecision.FAIL
        await self.process_manual_queue()
        return await read_task_control(self.redis_client, self.task.id)

    async def checkpoint(self, _order_index: int) -> CheckpointDecision:
        await trim_go_cache(self.task.code)
        command = await self._serve_between_nodes(status=TaskStatus.IN_PROGRESS)
        if command is CheckpointDecision.FAIL:
            return CheckpointDecision.FAIL
        if command is TaskControlCommand.STOP:
            return CheckpointDecision.STOP
        if (
            command is TaskControlCommand.PAUSE or command is TaskControlCommand.INTERRUPT
        ) and await consume_task_control(
            self.redis_client,
            self.task.id,
            command,
        ):
            return await self._stay_paused()
        return CheckpointDecision.CONTINUE

    async def pause_after_node(self) -> CheckpointDecision:
        """
        Раздел 13.1: отметка «пауза после» — та же пауза, что по кнопке.
        Нажатая заодно кнопка «Приостановить» второй паузы не даёт: «Продолжить»
        заменяет её команду в том же ключе.
        """
        command = await self._serve_between_nodes(status=TaskStatus.IN_PROGRESS)
        if command is CheckpointDecision.FAIL:
            return CheckpointDecision.FAIL
        if command is TaskControlCommand.STOP:
            return CheckpointDecision.STOP
        logger.info("task_paused_after_node", task_id=str(self.task.id))
        return await self._stay_paused()

    async def resume_pause(self) -> CheckpointDecision:
        """
        Сессия восстановлена в `paused` — сначала чат и ожидание команды пользователя.
        """
        self.resume_paused = False
        return await self._stay_paused(already_paused=True)

    async def _stay_paused(self, *, already_paused: bool = False) -> CheckpointDecision:
        """
        Раздел 14.2 «Приостановить»: сессия удерживается, ручные запросы
        выполняются, пайплайн ждёт «Продолжить» или «Остановить».

        Периодическая задача может параллельно перевести задачу в
        `rebase_conflict` — тогда compare-and-swap перехода проигрывает, и
        цикл сначала разбирает конфликт, а затем повторяет переход.
        """
        while not already_paused and not await self._try_transition(
            TaskStatus.IN_PROGRESS,
            TaskStatus.PAUSED,
        ):
            if not await self.resolve_rebase_conflict_if_any(resume_status=TaskStatus.IN_PROGRESS):
                return CheckpointDecision.FAIL
        logger.info("task_paused", task_id=str(self.task.id))
        while True:
            if await maintenance_active(self.redis_client):
                await wait_for_task_signal(
                    self.redis_client,
                    self.task.id,
                    timeout=_PAUSE_POLL_SECONDS,
                )
                continue
            command = await self._serve_between_nodes(status=TaskStatus.PAUSED)
            if command is TaskControlCommand.INTERRUPT:
                # Остановка могла прийти во время ручного запроса: подтвердим
                # её в следующем проходе, не ожидая очередного сигнала/таймера.
                continue
            if command is CheckpointDecision.FAIL:
                return CheckpointDecision.FAIL
            if command is TaskControlCommand.STOP:
                return CheckpointDecision.STOP
            if command is TaskControlCommand.RESUME:
                if not await self.resolve_rebase_conflict_if_any(resume_status=TaskStatus.PAUSED):
                    return CheckpointDecision.FAIL
                await require_session_owner()
                # Команда забирается только после перехода: проигранный
                # переход не должен терять «Продолжить».
                if not await self._try_transition(TaskStatus.PAUSED, TaskStatus.IN_PROGRESS):
                    continue
                # Если «Продолжить» уже заменил `stop`, consume его не тронет,
                # и следующая нода остановится, не начавшись (`run_stoppable`).
                await consume_task_control(
                    self.redis_client,
                    self.task.id,
                    TaskControlCommand.RESUME,
                )
                logger.info("task_resumed", task_id=str(self.task.id))
                return CheckpointDecision.CONTINUE
            await wait_for_task_signal(self.redis_client, self.task.id, timeout=_PAUSE_POLL_SECONDS)

    async def _try_transition(self, from_status: TaskStatus, to_status: TaskStatus) -> bool:
        try:
            await transition_task_status(
                db_session=self.db_session,
                task_id=self.task.id,
                from_status=from_status,
                to_status=to_status,
            )
        except ConflictError:
            logger.info(
                "task_status_changed_concurrently",
                task_id=str(self.task.id),
                expected_status=from_status,
            )
            return False
        await self.db_session.refresh(self.task)
        return True


async def _fail_task(db_session: AsyncSession, task: Task, *, failed_order_index: int) -> None:
    """
    Сбой или неразрешённый конфликт — из текущего статуса задачи.
    """
    await fail_task_from_current_status(
        db_session,
        task_id=task.id,
        failed_order_index=failed_order_index,
    )
    await db_session.refresh(task)


async def _finish_stopped_task(db_session: AsyncSession, task: Task) -> None:
    """Ручная остановка завершает задачу без выполнения оставшихся нод."""
    await cancel_task_runs(db_session, task.id)
    await db_session.refresh(task)
    await transition_task_status(
        db_session=db_session,
        task_id=task.id,
        from_status=task.status,
        to_status=TaskStatus.DONE,
        stopped_by_user=True,
    )
    await remove_go_cache(task.code)
    wake_task_dispatcher()


async def _settle_bridge_request(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    redis_client: Redis,
) -> None:
    """
    Раздел 6.5: «Переподключить», нажатое во время последней ноды, воркер
    выполнить уже не успеет — точки между нодами больше не будет.

    Запрос снимается, а статус `reconnecting` не остаётся навсегда: процесса
    сессии после прогона нет, мост закрыт.
    """
    requested = await consume_bridge_reconnect(redis_client, task_id)
    task = await db_session.get(Task, task_id, populate_existing=True)
    if task is None or bridge_unavailable(task):
        return
    if requested or task.remote_control_status is RemoteControlStatus.RECONNECTING:
        logger.info("bridge_reconnect_dropped_after_run", task_id=str(task_id))
        await record_bridge_status(db_session, task=task, status=RemoteControlStatus.DISCONNECTED)


async def _disconnect_quietly(session: ClaudeCodeSession) -> None:
    try:
        await session.disconnect()
    except Exception:  # noqa: BLE001 — уже обрабатываем исходную ошибку, эта вторична
        logger.exception("session_disconnect_failed")


def _defer_until_maintenance_ends(
    task_id: uuid.UUID,
    start_after_order_index: int | None,
    *,
    chat_only: bool = False,
    queued_only: bool = False,
    limit_resume: bool = False,
) -> None:
    """
    Раздел 20.6: во время обновления задача не берётся из очереди — таск
    откладывается и повторяет попытку, пока флаг обслуживания не снят.
    """
    logger.info("task_claim_deferred_by_maintenance", task_id=str(task_id))
    run_task_session.apply_async(
        args=[str(task_id)],
        kwargs={
            "start_after_order_index": start_after_order_index,
            "continuation": False,
            "chat_only": chat_only,
            **({"queued_only": True} if queued_only else {}),
            **({"limit_resume": True} if limit_resume else {}),
        },
        countdown=MAINTENANCE_RETRY_SECONDS,
    )


def _schedule_limit_resume(task_id: uuid.UUID, until: datetime) -> None:
    """
    Раздел 19.7: продолжение в момент сброса. Потерянную или повторную
    доставку страхует и гасит `check_llm_account_limits` и compare-and-swap.
    """
    run_task_session.apply_async(args=[str(task_id)], kwargs={"limit_resume": True}, eta=until)


async def _persist_session_id(
    db_session: AsyncSession,
    *,
    task: Task,
    session: ClaudeCodeSession,
) -> None:
    """Продолжение — `resume` той же сессии: её `session_id` сохраняется до выхода."""
    if session.session_id is not None and session.session_id != task.session_id:
        await db_session.execute(
            sa.update(Task).where(Task.id == task.id).values(session_id=session.session_id),
        )
        await db_session.commit()
        await db_session.refresh(task, ["session_id"])


async def _wait_for_limit(
    db_session: AsyncSession,
    *,
    task: Task,
    wait: LlmLimitWaitError,
    redis_client: Redis,
) -> None:
    """
    Раздел 19.7 «Ожидание лимита»: задача уходит в `awaiting_limit`, процесс
    воркера освобождается. Нажатое заодно «Остановить» — остановка вместо
    ожидания, «Приостановить» — пауза после сброса.
    """
    command = await read_task_control(redis_client, task.id)
    if command is TaskControlCommand.STOP:
        await _finish_stopped_task(db_session, task)
        return
    if command is TaskControlCommand.INTERRUPT and await consume_task_control(
        redis_client, task.id, command
    ):
        if task.status is not TaskStatus.PAUSED:
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=task.status,
                to_status=TaskStatus.PAUSED,
            )
        # Владелец освободит сессию при выходе; восстановление удержит паузу.
        restore_paused_task.apply_async(
            args=[str(task.id)], countdown=_PAUSED_RECOVERY_DELAY_SECONDS
        )
        return
    paused = command is TaskControlCommand.PAUSE and await consume_task_control(
        redis_client, task.id, command
    )
    if await enter_limit_wait(
        db_session,
        task=task,
        until=wait.until,
        redis_client=redis_client,
        paused=paused,
        attempt=wait.attempt,
    ):
        _schedule_limit_resume(task.id, wait.until)
        return
    await _fail_task(
        db_session,
        task,
        failed_order_index=await first_unfinished_order_index(db_session, task.id),
    )


async def _run_task_session_async(
    task_id: uuid.UUID,
    *,
    start_after_order_index: int | None,
    continuation: bool,
    chat_only: bool = False,
    queued_only: bool = False,
    limit_resume: bool = False,
) -> None:
    with bind_task_context(task_id):
        if chat_only:
            await _run_chat_in_context(task_id)
            return
        if limit_resume:
            await _resume_after_limit_in_context(task_id)
            return
        await _run_task_session_in_context(
            task_id,
            start_after_order_index=start_after_order_index,
            continuation=continuation,
            queued_only=queued_only,
        )


async def _run_chat_in_context(task_id: uuid.UUID) -> None:
    """
    Раздел 14.4: воркер берёт сессию задачи в `refining`, выполняет очередь
    ручных запросов и отпускает процесс. Сообщение, пришедшее, когда воркер
    уже выходил, получает новый проход — после снятия пульса. После сбоя
    прохода нет: оставшиеся запросы заберёт чат следующего сообщения, иначе
    их отменит `expire_stale_manual_queue_requests`, а не цикл падений.
    """
    async with async_session_factory() as db_session, redis_connection() as redis_client:
        if await maintenance_active(redis_client):
            _defer_until_maintenance_ends(task_id, None, chat_only=True)
            return
        succeeded = False
        try:
            async with keep_session_heartbeat(
                redis_client,
                task_id,
                acquire_timeout=SESSION_OWNER_WAIT_SECONDS,
            ):
                task = await start_chat(db_session, task_id=task_id)
                if task is None:
                    return
                succeeded = await _run_owned_chat(db_session, task=task, redis_client=redis_client)
        except SessionAlreadyOwnedError:
            # Сессию держит другой воркер — он и заберёт новое сообщение.
            logger.info("task_session_already_owned", task_id=str(task_id))
            return
        if succeeded and await chat_has_pending_requests(db_session, task_id=task_id):
            logger.info("refining_chat_followup_scheduled", task_id=str(task_id))
            run_task_session.delay(str(task_id), chat_only=True)


async def _run_owned_chat(db_session: AsyncSession, *, task: Task, redis_client: Redis) -> bool:
    """
    `False` — проход чата прервался ошибкой, командой остановки или ушёл
    ждать сброса лимита.
    """
    wait: LlmLimitWaitError | None = None
    try:
        # Чат после возврата из failed — новый запуск: прежняя команда stop
        # не должна блокировать очередь сообщений и порождать повторные проходы.
        await clear_task_control(redis_client, task.id)
        async with (
            llm_session_token(redis_client, task.id) as session_token,
            open_cliproxy_client() as cliproxy,
        ):
            await _run_chat(
                db_session,
                task=task,
                redis_client=redis_client,
                lane=_LlmLane(
                    session_token=session_token,
                    router=TaskAccountRouter(
                        db_session=db_session,
                        redis_client=redis_client,
                        task=task,
                        cliproxy=cliproxy,
                    ),
                ),
            )
    except LlmLimitWaitError as exc:
        wait = exc
    except Exception as exc:
        # Раздел 14.4: сбой чата закрывает запрос с ошибкой, задача остаётся
        # в `refining` — в `failed` она не переходит.
        logger.exception("refining_chat_failed", task_id=str(task.id))
        await settle_chat_after_error(db_session, task_id=task.id, error=exc)
        return False
    finally:
        with contextlib.suppress(SessionOwnershipLostError):
            await require_session_owner()
            await finish_chat(db_session, task_id=task.id)
    stopped = await read_task_control(redis_client, task.id) is TaskControlCommand.STOP
    if wait is None:
        return not stopped
    # Остановленный чат не ждёт: запросы остаются в очереди «Уточняется».
    if not stopped and await enter_limit_wait(
        db_session,
        task=task,
        until=wait.until,
        redis_client=redis_client,
    ):
        _schedule_limit_resume(task.id, wait.until)
    return False


async def _run_chat(
    db_session: AsyncSession,
    *,
    task: Task,
    redis_client: Redis,
    lane: _LlmLane,
) -> None:
    """Мост удалённого управления в чате не поднимается — сессия живёт один проход."""
    repos_root = resolve_repos_root()
    added = await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
    workspace = await prepare_task_workspace(db_session, task=task, repos_root=repos_root)
    active_node_context = ActiveNodeContext()
    make_client = await _build_client_factory(
        db_session,
        task=task,
        workspace=workspace,
        can_use_tool=build_can_use_tool_callback(
            context=active_node_context,
            session_factory=async_session_factory,
            redis_client=redis_client,
        ),
        session_token=lane.session_token,
    )
    start_plan = plan_session_start(existing_session_id=task.session_id)
    if start_plan.resume_session_id is None and make_client.has_llm:
        await record_new_session(db_session, task_id=task.id)
    session = ClaudeCodeSession(
        client=make_client(
            resume_session_id=start_plan.resume_session_id, enable_remote_control=False
        ),
        publication_guard=make_client.publication_guard,
        on_text_delta=build_output_publisher(redis_client, active_node_context),
        on_activity=ActivityPublisher(redis_client, active_node_context),
        on_usage=UsageRecorder(active_node_context),
        on_abort=active_node_context.cancel_decision_wait,
        on_rate_limit=lane.router.record_rate_limit,
        router=lane.router,
    )
    if start_plan.resume_session_id is not None:
        session.add_notice(added_repositories_notice(workspace, added))
    active_node_context.output_length = session.turn_text_length
    active_node_context.user_wait_clock = session.user_wait_clock
    await session.connect()
    try:
        await process_manual_queue_once(
            db_session,
            task=task,
            claude_session=session,
            repos_path=workspace,
            redis_client=redis_client,
            active_node_context=active_node_context,
            limit_gate=lane.router.limit_gate,
        )
    finally:
        # Раздел 14.4: «Выполнить» продолжит ту же сессию — и после сбоя хода.
        try:
            with contextlib.suppress(SessionOwnershipLostError):
                await require_session_owner()
                await _persist_session_id(db_session, task=task, session=session)
        finally:
            await _disconnect_quietly(session)


async def _resume_after_limit_in_context(task_id: uuid.UUID) -> None:
    """
    Раздел 19.7: сброс лимита наступил — под пульсом сессии задача
    compare-and-swap возвращается в прежний статус и продолжает с той же
    ноды в той же сессии. Чат «Уточняется» продолжает новый проход чата.
    Повторная доставка, увидевшая другой статус, ничего не меняет.
    """
    async with async_session_factory() as db_session, redis_connection() as redis_client:
        task = await db_session.get(Task, task_id)
        if task is None or task.status is not TaskStatus.AWAITING_LIMIT:
            return
        if await maintenance_active(redis_client):
            _defer_until_maintenance_ends(task_id, None, limit_resume=True)
            return
        try:
            async with keep_session_heartbeat(
                redis_client,
                task_id,
                acquire_timeout=SESSION_OWNER_WAIT_SECONDS,
            ):
                resume = await leave_limit_wait(db_session, task=task)
                if resume is None:
                    return
                # Раздел 14.4: ожидание кончилось — очередь автора снова запускается.
                wake_task_dispatcher()
                if resume.status is not TaskStatus.REFINING:
                    start_after = None if resume.order_index is None else resume.order_index - 1
                    await _run_owned_session(
                        db_session,
                        task=task,
                        redis_client=redis_client,
                        start_after_order_index=start_after,
                        continuation=True,
                        resume_paused=resume.status is TaskStatus.PAUSED,
                        first_attempt=resume.attempt,
                    )
                    return
        except SessionAlreadyOwnedError:
            logger.info("task_session_already_owned", task_id=str(task_id))
            return
        # Чат продолжает новый проход — уже после снятия пульса.
        if await chat_has_pending_requests(db_session, task_id=task_id):
            run_task_session.delay(str(task_id), chat_only=True)


async def _run_task_session_in_context(
    task_id: uuid.UUID,
    *,
    start_after_order_index: int | None,
    continuation: bool,
    queued_only: bool = False,
) -> None:
    async with async_session_factory() as db_session:
        task = await db_session.get(Task, task_id)
        if task is None:
            logger.warning("task_not_found", task_id=str(task_id))
            return
        # Повторная доставка очереди не перезапускает failed и не ждёт
        # владельца уже работающей сессии. CAS ниже повторяет проверку.
        if queued_only and task.status is not TaskStatus.QUEUED:
            return
        async with redis_connection() as redis_client:
            if not continuation and await maintenance_active(redis_client):
                _defer_until_maintenance_ends(
                    task_id,
                    start_after_order_index,
                    queued_only=queued_only,
                )
                return
            try:
                # Раздел 17.4: сначала владение сессией, затем статус — второй
                # исполнитель той же задачи уходит, ничего не изменив.
                async with keep_session_heartbeat(
                    redis_client,
                    task_id,
                    acquire_timeout=SESSION_OWNER_WAIT_SECONDS,
                ):
                    if not await _claim_task(
                        db_session,
                        task,
                        continuation=continuation,
                        queued_only=queued_only,
                    ):
                        return
                    await _run_owned_session(
                        db_session,
                        task=task,
                        redis_client=redis_client,
                        start_after_order_index=start_after_order_index,
                        continuation=continuation,
                    )
            except SessionAlreadyOwnedError:
                logger.info("task_session_already_owned", task_id=str(task_id))


async def _run_owned_session(
    db_session: AsyncSession,
    *,
    task: Task,
    redis_client: Redis,
    start_after_order_index: int | None,
    continuation: bool,
    resume_paused: bool = False,
    first_attempt: int = 1,
    on_paused_ready: Callable[[], Awaitable[None]] | None = None,
) -> None:
    try:
        if not continuation:
            # Команда, адресованная прошлому прогону, к этому не относится.
            await clear_task_control(redis_client, task.id)
        async with (
            llm_session_token(redis_client, task.id) as session_token,
            open_cliproxy_client() as cliproxy,
        ):
            await _run_claimed_task(
                db_session,
                task=task,
                redis_client=redis_client,
                lane=_LlmLane(
                    session_token=session_token,
                    router=TaskAccountRouter(
                        db_session=db_session,
                        redis_client=redis_client,
                        task=task,
                        cliproxy=cliproxy,
                    ),
                ),
                start_after_order_index=start_after_order_index,
                resume_paused=resume_paused,
                first_attempt=first_attempt,
                on_paused_ready=on_paused_ready,
            )
    except Exception as exc:
        # Раздел 17.3: любая ошибка сессии переводит задачу в `failed`,
        # а не оставляет её в `in_progress` навсегда.
        logger.exception("task_session_failed", task_id=str(task.id))
        await fail_task_after_error(db_session, task_id=task.id, error=exc)
    finally:
        with contextlib.suppress(SessionOwnershipLostError):
            await require_session_owner()
            await _settle_bridge_request(db_session, task_id=task.id, redis_client=redis_client)


@dataclass(frozen=True, slots=True)
class _LlmLane:
    """
    Путь сессии задачи к модели (раздел 19.7): токен для `llm-gateway` и
    роутер, выбирающий аккаунт на каждый ход, — на всё время работы воркера.
    """

    session_token: str
    router: TaskAccountRouter


async def _summarize_parent_in_fork(
    db_session: AsyncSession,
    *,
    summary: TaskParentSummary,
    child: Task,
    parent: Task,
    repos_root: Path,
    lane: _LlmLane,
) -> None:
    """
    Пересказ в ответвлении сессии свободного родителя: его история не
    меняется, а процесс CLI живёт только на время одного хода.
    """
    assert parent.session_id is not None
    parent_root = task_root(repos_root, parent)
    # После очистки репозиториев родителя его папки может не быть, а resume
    # ищет историю сессии по рабочей директории.
    parent_root.mkdir(parents=True, exist_ok=True)
    # История — в директории сессии родителя, а модель — по маршруту дочерней задачи.
    parent_config_dir = session_config_dir(parent.code)
    prompt_texts = await load_prompt_texts(db_session)
    options = build_claude_agent_options(
        resume_session_id=parent.session_id,
        prompt_texts=prompt_texts,
        cwd=str(parent_root),
        permission_mode=None,
        mcp_servers={},
        claude_config_dir=str(parent_config_dir),
        enable_remote_control=False,
        can_use_tool=deny_all_tools,
        fork_session=True,
        cli_path=str(SESSION_CLI_PATH),
        # Контейнер пересказа — часть сессии дочерней задачи: метка её.
        cli_env=await build_session_cli_env(
            task_id=child.id,
            cwd=parent_root,
            config_dir=parent_config_dir,
            session_token=lane.session_token,
            twg_environment=await session_environment(db_session, child.created_by),
        ),
    )
    ensure_history_retention(str(parent_config_dir), days=history_retention_days())
    summary_context = ActiveNodeContext()
    fork = ClaudeCodeSession(
        client=TrackerSdkClient(options=options, prompt_texts=prompt_texts),
        on_usage=UsageRecorder(summary_context),
        router=lane.router,
        handoff_context=await handoff_context(db_session, parent),
    )
    try:
        await fork.connect()
    except (ClaudeSDKError, AgentError):
        logger.exception("parent_summary_fork_failed", task_id=str(child.id))
        await mark_parent_summary_unavailable(
            db_session,
            summary=summary,
            reason=REASON_SUMMARY_FAILED,
        )
        return
    try:
        await summarize_parent_in_fork(
            db_session,
            summary=summary,
            child=child,
            parent=parent,
            claude_session=fork,
            timeout_seconds=(await resolve_execution_settings(db_session)).timeout_seconds,
            active_node_context=summary_context,
        )
    finally:
        await _disconnect_quietly(fork)


async def _wait_for_parent_resume(
    db_session: AsyncSession,
    *,
    task: Task,
    redis_client: Redis,
    on_paused_ready: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """
    Пауза до получения контекста: не запускает ни SDK, ни пайплайн.
    """
    await consume_task_control(redis_client, task.id, TaskControlCommand.INTERRUPT)
    if task.status is not TaskStatus.PAUSED:
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=task.status,
            to_status=TaskStatus.PAUSED,
        )
    if on_paused_ready is not None:
        await on_paused_ready()
    while True:
        await require_session_owner()
        command = await read_task_control(redis_client, task.id)
        if command is TaskControlCommand.STOP:
            return False
        if command is TaskControlCommand.RESUME and not await maintenance_active(redis_client):
            await transition_task_status(
                db_session=db_session,
                task_id=task.id,
                from_status=TaskStatus.PAUSED,
                to_status=TaskStatus.IN_PROGRESS,
            )
            await consume_task_control(redis_client, task.id, command)
            return True
        await wait_for_task_signal(redis_client, task.id, timeout=_PAUSE_POLL_SECONDS)


async def _obtain_parent_summary(
    *,
    db_session: AsyncSession,
    task: Task,
    redis_client: Redis,
    repos_root: Path,
    lane: _LlmLane,
    on_paused_ready: Callable[[], Awaitable[None]] | None = None,
) -> TaskParentSummary | None:
    """
    Раздел 3.1 `use_parent_summary`: пересказ родителя до старта своей
    сессии; `None` — задачу остановили, пока она ждала очередь родителя.
    """
    summary = await get_or_request_parent_summary(db_session, child=task, redis_client=redis_client)
    if summary.delivered_at is not None:
        return summary

    async def stop_requested() -> bool:
        nonlocal on_paused_ready
        command = await read_task_control(redis_client, task.id)
        if command is TaskControlCommand.STOP:
            return True
        if command is TaskControlCommand.INTERRUPT or task.status is TaskStatus.PAUSED:
            ready = on_paused_ready
            on_paused_ready = None
            return not await _wait_for_parent_resume(
                db_session,
                task=task,
                redis_client=redis_client,
                on_paused_ready=ready,
            )
        return False

    if await stop_requested():
        return None
    if not await wait_for_parent_summary(
        db_session,
        summary=summary,
        redis_client=redis_client,
        is_stop_requested=stop_requested,
    ):
        return None
    if await stop_requested():
        return None
    if summary.status is not ParentSummaryStatus.PENDING:
        return summary
    parent = await db_session.get(Task, summary.parent_task_id, populate_existing=True)
    if parent is None or parent.session_id is None:
        await mark_parent_summary_unavailable(db_session, summary=summary, reason=REASON_NO_SESSION)
        return summary
    await check_limit_gate(lane.router.limit_gate, node_type=NodeType.PLAIN_PROMPT)
    await _summarize_parent_in_fork(
        db_session,
        summary=summary,
        child=task,
        parent=parent,
        repos_root=repos_root,
        lane=lane,
    )
    return summary


@dataclass(frozen=True, slots=True)
class _SessionClientFactory:
    """
    Клиент сессии задачи: новый процесс CLI в контейнере сессии (раздел
    19.3) — при старте, переподключении моста и восстановлении после сбоя;
    без LLM — офлайн-клиент (`services/task_launch.task_uses_llm`).
    """

    task: Task
    has_llm: bool
    workspace: Path
    artifacts_dir: Path
    config_dir: Path
    mcp_servers: dict[str, McpServerConfig]
    can_use_tool: CanUseTool
    cli_env: dict[str, str]
    knowledge_dirs: tuple[str, ...] = ()
    publication_guard: GitPublicationGuard | None = None
    prompt_texts: PromptTexts = field(default_factory=dict)
    handoff_context: str = ""

    def __call__(
        self,
        *,
        resume_session_id: str | None,
        enable_remote_control: bool,
    ) -> ClaudeAgentClientProtocol:
        if not self.has_llm:
            return OfflineAgentClient()
        options = build_claude_agent_options(
            resume_session_id=resume_session_id,
            prompt_texts=self.prompt_texts,
            cwd=str(self.workspace),
            permission_mode=self.task.current_permission_mode,
            mcp_servers=self.mcp_servers,
            claude_config_dir=str(self.config_dir),
            enable_remote_control=enable_remote_control,
            can_use_tool=self.can_use_tool,
            add_dirs=[str(self.artifacts_dir), *self.knowledge_dirs],
            cli_path=str(SESSION_CLI_PATH),
            cli_env=self.cli_env,
        )
        client = TrackerSdkClient(options=options, prompt_texts=self.prompt_texts)
        client.runtime_options = options
        client.handoff_context = self.handoff_context
        return client


async def _build_client_factory(
    db_session: AsyncSession,
    *,
    task: Task,
    workspace: Path,
    can_use_tool: CanUseTool,
    session_token: str,
) -> _SessionClientFactory:
    publication_guard = GitPublicationGuard()
    config_dir = session_config_dir(task.code)
    artifacts_dir = task_artifacts_dir(task.code)
    has_llm = await task_uses_llm(db_session, task)
    knowledge_owner = await _knowledge_owner(db_session, task)
    knowledge_sections = await section_snapshot(db_session, user=knowledge_owner)
    cli_env = (
        await build_session_cli_env(
            task_id=task.id,
            cwd=workspace,
            config_dir=config_dir,
            session_token=session_token,
            twg_environment=await session_environment(db_session, task.created_by),
            artifacts_dir=artifacts_dir,
            knowledge_mounts=await knowledge_mounts(
                db_session, user=knowledge_owner, sections=knowledge_sections
            ),
        )
        if has_llm
        else {}
    )
    # Раздел 6.4: история сессии нужна, пока существует задача (resume, пересказ).
    ensure_history_retention(str(config_dir), days=history_retention_days())
    return _SessionClientFactory(
        handoff_context=await handoff_context(db_session, task),
        prompt_texts=await load_prompt_texts(db_session),
        task=task,
        has_llm=has_llm,
        workspace=workspace,
        artifacts_dir=artifacts_dir,
        config_dir=config_dir,
        mcp_servers={
            "tracker-tests": await build_test_tools(task),
            **await _resolve_mcp_servers_for_task(db_session, task),
            "tracker-git": await build_git_tools(task, publication_guard=publication_guard),
            "tracker-knowledge": await build_knowledge_tools(
                db_session, task=task, sections=knowledge_sections
            ),
        },
        can_use_tool=can_use_tool,
        cli_env=cli_env,
        publication_guard=publication_guard,
        knowledge_dirs=tuple(
            f"/workspace/knowledge/{section.id}" for section in knowledge_sections
        ),
    )


async def _run_claimed_task(
    db_session: AsyncSession,
    *,
    task: Task,
    redis_client: Redis,
    lane: _LlmLane,
    start_after_order_index: int | None,
    resume_paused: bool = False,
    first_attempt: int = 1,
    on_paused_ready: Callable[[], Awaitable[None]] | None = None,
) -> None:
    repos_root = resolve_repos_root()
    added = await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
    workspace = await prepare_task_workspace(db_session, task=task, repos_root=repos_root)

    parent_summary = None
    if needs_parent_summary(task):
        try:
            parent_summary = await _obtain_parent_summary(
                db_session=db_session,
                task=task,
                redis_client=redis_client,
                repos_root=repos_root,
                lane=lane,
                on_paused_ready=on_paused_ready,
            )
        except LlmLimitWaitError as wait:
            # Пересказ в ответвлении сессии родителя повторится после сброса.
            await _wait_for_limit(db_session, task=task, wait=wait, redis_client=redis_client)
            return
        resume_paused = resume_paused and task.status is TaskStatus.PAUSED
        if parent_summary is None:
            logger.info("task_stopped_while_waiting_parent_summary", task_id=str(task.id))
            await _finish_stopped_task(db_session, task)
            return

    active_node_context = ActiveNodeContext()
    make_client = await _build_client_factory(
        db_session,
        task=task,
        workspace=workspace,
        can_use_tool=build_can_use_tool_callback(
            context=active_node_context,
            session_factory=async_session_factory,
            redis_client=redis_client,
        ),
        session_token=lane.session_token,
    )
    start_plan = plan_session_start(existing_session_id=task.session_id)
    if start_plan.resume_session_id is None and make_client.has_llm:
        await record_new_session(db_session, task_id=task.id)
    enable_remote_control = (
        start_plan.enable_remote_control and make_client.has_llm and not bridge_unavailable(task)
    )
    injector = PromptInjector(task_id=task.id, session_factory=async_session_factory)
    session = ClaudeCodeSession(
        client=make_client(
            resume_session_id=start_plan.resume_session_id,
            enable_remote_control=enable_remote_control,
        ),
        on_text_delta=build_output_publisher(redis_client, active_node_context),
        on_activity=ActivityPublisher(redis_client, active_node_context),
        on_usage=UsageRecorder(active_node_context),
        on_abort=active_node_context.cancel_decision_wait,
        on_rate_limit=lane.router.record_rate_limit,
        router=lane.router,
        injection_observer=injector,
        publication_guard=make_client.publication_guard,
    )
    injector.bind(session)
    if start_plan.resume_session_id is not None:
        # Продолжение сессии: о репозиториях, добавленных до запуска, агент
        # иначе не узнает (раздел 3.2).
        session.add_notice(added_repositories_notice(workspace, added))
    active_node_context.output_length = session.turn_text_length
    active_node_context.user_wait_clock = session.user_wait_clock

    async def refresh_prompts() -> None:
        latest = await load_prompt_texts(db_session)
        make_client.prompt_texts.clear()
        make_client.prompt_texts.update(latest)

    control = _SessionControl(
        refresh_prompts=refresh_prompts,
        db_session=db_session,
        task=task,
        claude_session=session,
        workspace=workspace,
        redis_client=redis_client,
        active_node_context=active_node_context,
        bridge_client_factory=lambda session_id: make_client(
            resume_session_id=session_id,
            enable_remote_control=True,
        ),
        recovery_client_factory=lambda session_id: make_client(
            resume_session_id=session_id,
            enable_remote_control=enable_remote_control,
        ),
        has_llm=make_client.has_llm,
        limit_gate=lane.router.limit_gate if make_client.has_llm else None,
        resume_paused=resume_paused,
        first_attempt=first_attempt,
        on_paused_ready=on_paused_ready,
    )
    await session.connect()
    if enable_remote_control:
        await record_bridge_status(db_session, task=task, status=RemoteControlStatus.CONNECTED)
    async with _serving_injections(
        db_session,
        task_id=task.id,
        redis_client=redis_client,
        injector=injector,
        enabled=make_client.has_llm,
    ):
        try:
            outcome, rebase_resolved = await _run_connected_session(
                db_session,
                control=control,
                parent_summary=parent_summary,
                start_after_order_index=start_after_order_index,
            )
        except LlmLimitWaitError as wait:
            await _persist_session_id(db_session, task=task, session=session)
            await _disconnect_quietly(session)
            await _wait_for_limit(db_session, task=task, wait=wait, redis_client=redis_client)
            return
        except BaseException:
            await _disconnect_quietly(session)
            raise

    if outcome is not None and outcome.context_cleared_at_order_index is not None:
        # Раздел 11.5: оркестратор уже оборвал сессию. Следующий таск начнёт
        # со свежей сессией с этой точки — без повторного захвата статуса.
        run_task_session.apply_async(
            args=[str(task.id)],
            kwargs={
                "start_after_order_index": outcome.context_cleared_at_order_index,
                "continuation": True,
            },
            countdown=_CONTINUATION_COUNTDOWN_SECONDS,
        )
        return
    await session.disconnect()
    await require_session_owner()
    await _settle_pipeline_run(
        db_session,
        task=task,
        outcome=outcome,
        rebase_resolved=rebase_resolved,
        repos_root=repos_root,
        redis_client=redis_client,
    )


@contextlib.asynccontextmanager
async def _serving_injections(
    db_session: AsyncSession,
    *,
    task_id: uuid.UUID,
    redis_client: Redis,
    injector: PromptInjector,
    enabled: bool,
) -> AsyncIterator[None]:
    """
    Раздел 7.3: пока сессия задачи жива, воркер исполняет команды «Влить в
    текущий ход» / «Отменить». Запросы, застрявшие в `injected` после падения,
    возвращаются в очередь при входе и при выходе.
    """
    if not enabled:
        yield
        return
    await injector.recover(db_session)
    listener = asyncio.create_task(serve_injection_commands(redis_client, task_id, injector))
    try:
        yield
    finally:
        listener.cancel()
        # `wait` не пробрасывает ни отмену слушателя, ни его ошибку, зато отмена самой
        # сессии во время ожидания не теряется. Слушатель вспомогательный: его сбой не
        # должен ни подменять исход сессии, ни ронять уже успешно завершённый прогон.
        await asyncio.wait({listener})
        if not listener.cancelled() and listener.exception() is not None:
            logger.error(
                "injection_listener_failed",
                task_id=str(task_id),
                error_type=type(listener.exception()).__name__,
            )
        try:
            await injector.recover(db_session)
        except SQLAlchemyError:
            # Сессия БД могла остаться в сбойной транзакции — сбрасываем её.
            logger.exception("injection_leftover_return_failed", task_id=str(task_id))
            with contextlib.suppress(SQLAlchemyError):
                await db_session.rollback()


async def _pipeline_control_checkpoint(
    db_session: AsyncSession,
    *,
    control: _SessionControl,
    completed: bool,
) -> tuple[TaskControlCommand | None, bool]:
    rebase_resolved = True
    if completed:
        rebase_resolved = await control.resolve_rebase_conflict_if_any(
            resume_status=TaskStatus.IN_PROGRESS,
        )
        if rebase_resolved:
            # Закрытие приёма берёт ту же блокировку, что API остановки.
            await close_manual_requests(db_session, control.task.id)
            await control.process_manual_queue()
    command = await read_task_control(control.redis_client, control.task.id)
    return command, rebase_resolved


async def _run_connected_session(
    db_session: AsyncSession,
    *,
    control: _SessionControl,
    parent_summary: TaskParentSummary | None,
    start_after_order_index: int | None,
) -> tuple[PipelineRunOutcome | None, bool]:
    """
    Пересказ родителя, прогон пайплайна и работа после последней ноды;
    ``None`` вместо итога прогона — пайплайн не начался из-за конфликта
    ребейза. Второй элемент — конфликт ребейза разобран.
    """
    task = control.task
    session = control.claude_session
    if control.resume_paused:
        await require_session_owner()
        if control.on_paused_ready is not None:
            await control.on_paused_ready()
        decision = await control.resume_pause()
        if decision is not CheckpointDecision.CONTINUE:
            resume_index = 0 if start_after_order_index is None else start_after_order_index + 1
            return PipelineRunOutcome(
                completed=False,
                failed_order_index=resume_index,
                stopped=decision is CheckpointDecision.STOP,
            ), True
    if parent_summary is not None and parent_summary.delivered_at is None:
        if parent_summary.status is ParentSummaryStatus.READY:
            # Пересказ — ход модели: на пороге он ждёт сброса и не теряется.
            await check_limit_gate(control.limit_gate, node_type=NodeType.PLAIN_PROMPT)
        await deliver_parent_summary(
            db_session,
            child=task,
            summary=parent_summary,
            claude_session=session,
            timeout_seconds=(await resolve_execution_settings(db_session)).timeout_seconds,
            active_node_context=control.active_node_context,
        )
    # Конфликт, оставшийся от прошлого прогона (перезапуск из `failed`,
    # продолжение после `clear_context`), — до первой же ноды.
    if not await control.resolve_rebase_conflict_if_any(resume_status=TaskStatus.IN_PROGRESS):
        return None, False
    while True:
        outcome = await run_pipeline(
            db_session=db_session,
            task=task,
            claude_session=session,
            repos_path=control.workspace,
            start_after_order_index=start_after_order_index,
            active_node_context=control.active_node_context,
            checkpoint=control.checkpoint,
            pause_after_node=control.pause_after_node,
            stop_guard=StopGuard(redis_client=control.redis_client, task_id=task.id),
            recover_session=control.recover_session,
            limit_gate=control.limit_gate,
            first_attempt=control.first_attempt,
        )
        while True:
            command, rebase_resolved = await _pipeline_control_checkpoint(
                db_session,
                control=control,
                completed=outcome.completed,
            )
            if command is TaskControlCommand.STOP:
                return PipelineRunOutcome(completed=False, stopped=True), True
            if command is not TaskControlCommand.INTERRUPT and not outcome.stopped:
                return outcome, rebase_resolved
            if command is TaskControlCommand.INTERRUPT:
                await consume_task_control(control.redis_client, task.id, command)
            task.manual_requests_closed = False
            await db_session.commit()
            decision = await control._stay_paused()
            if decision is not CheckpointDecision.CONTINUE:
                return PipelineRunOutcome(
                    completed=False,
                    stopped=decision is CheckpointDecision.STOP,
                    failed_order_index=await first_unfinished_order_index(db_session, task.id),
                ), True
            # После продолжения завершённого пайплайна снова закрываем приём
            # и проверяем команды; прерванную ноду запускаем заново отдельно.
            if outcome.completed or outcome.context_cleared_at_order_index is not None:
                if outcome.context_cleared_at_order_index is not None:
                    command = await read_task_control(control.redis_client, task.id)
                    if command not in (TaskControlCommand.STOP, TaskControlCommand.INTERRUPT):
                        return outcome, rebase_resolved
                continue
            if outcome.failed_order_index is not None:
                start_after_order_index = outcome.failed_order_index - 1
            break


async def _settle_pipeline_run(
    db_session: AsyncSession,
    *,
    task: Task,
    outcome: PipelineRunOutcome | None,
    rebase_resolved: bool,
    repos_root: Path,
    redis_client: Redis,
) -> None:
    """Итог прогона: пуш и `done`, либо `failed` с нодой, откуда продолжить."""
    if outcome is None or (outcome.completed and not rebase_resolved):
        await _fail_task(
            db_session,
            task,
            failed_order_index=await first_unfinished_order_index(db_session, task.id),
        )
    elif outcome.completed:
        await close_manual_requests(db_session, task.id)
        await ensure_manual_requests_drained(db_session, task.id)
        await push_task_workspace(
            db_session,
            task=task,
            repos_root=repos_root,
            redis_client=redis_client,
        )
        await transition_task_status(
            db_session=db_session,
            task_id=task.id,
            from_status=TaskStatus.IN_PROGRESS,
            to_status=TaskStatus.DONE,
        )
        await remove_go_cache(task.code)
        # Раздел 14.4: `done` освобождает слот автора.
        wake_task_dispatcher()
    elif outcome.stopped:
        logger.info("task_stopped_by_user", task_id=str(task.id))
        await _finish_stopped_task(db_session, task)
    elif outcome.failed_order_index is not None:
        await _fail_task(db_session, task, failed_order_index=outcome.failed_order_index)


async def _knowledge_owner(db_session: AsyncSession, task: Task) -> User:
    user = await db_session.get(User, task.created_by)
    if user is None:
        raise RuntimeError("Автор задачи не найден")
    return user
