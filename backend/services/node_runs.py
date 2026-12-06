"""
Запись выполнения в `node_logs` (раздел 3.1, 13.4 ТЗ) — одинаковая у нод
пайплайна, ручных запросов, пересказа родителя и разбора конфликта ребейза:
запись `running` фиксируется до хода агента, затем — итог или остановка.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from db.models.enums import NodeLogStatus, NodeType
from services.plan_execution import PLAN_COMPLETE

# Причина в ленте (раздел 15.2); подробности сбоя — в `app_logs`, не пользователю.
SESSION_ERROR_MESSAGE = "Сбой сессии Claude Code — подробности в журнале ошибок у администратора"

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from clients.agent_session import AgentSession as ClaudeCodeSession
    from db.models.logs import NodeLog
    from services.llm_routing import TurnRoute
    from services.nodes.dispatch import NodeExecutionOutcome


async def start_node_log(db_session: AsyncSession, node_log: NodeLog) -> NodeLog:
    """
    Запись `running` видна ленте и callback разрешений (его сессии БД) до
    начала выполнения — поэтому сразу коммитится.
    """
    node_log.status = NodeLogStatus.RUNNING
    node_log.started_at = datetime.now(UTC)
    db_session.add(node_log)
    await db_session.commit()
    return node_log


def record_turn_route(node_log: NodeLog, route: TurnRoute | None) -> None:
    """
    Аккаунт, модель и уровень (после перевода провайдеру), которыми выполнен
    ход, причина смены аккаунта, если он сменился, и сжат ли контекст перед ним.
    """
    if route is None:
        return
    node_log.llm_account_id = route.account_id
    node_log.llm_model = route.model
    node_log.reasoning_effort = route.provider_effort
    node_log.llm_switch_reason = route.switch_reason
    node_log.llm_context_compacted = route.context_compacted


def mark_node_log_stopped(
    node_log: NodeLog,
    *,
    node_type: NodeType | None,
    claude_session: ClaudeCodeSession,
) -> None:
    """
    Остановка пользователем. Раздел 6.4: полученная до остановки часть
    ответа агента не теряется; у скрипта ответа агента нет.
    """
    node_log.finished_at = datetime.now(UTC)
    node_log.status = NodeLogStatus.STOPPED
    record_activity_expected(node_log, claude_session)
    if node_type is not NodeType.SCRIPT:
        node_log.llm_output_text = claude_session.take_partial_turn_text()
        record_turn_route(node_log, claude_session.turn_route)


def apply_node_outcome(
    node_log: NodeLog,
    outcome: NodeExecutionOutcome,
    *,
    success: bool | None = None,
    claude_session: ClaudeCodeSession | None = None,
) -> None:
    """
    Итог выполнения; ``success`` — когда успех определяется не только ходом
    агента (например, конфликт ребейза должен быть ещё и разобран).
    """
    record_activity_expected(node_log, claude_session)
    succeeded = outcome.success if success is None else success
    if succeeded and node_log.plan_execution is not None:
        node_log.plan_execution = {**node_log.plan_execution, "phase": PLAN_COMPLETE}
        node_log.pending_plan_text = node_log.plan_execution.get("plan")
    node_log.finished_at = datetime.now(UTC)
    node_log.llm_output_text = outcome.llm_output_text
    if outcome.result_payload is not None and node_log.decision_output_offset is not None:
        # result SDK содержит только итог, старое смещение относилось ко всему потоку.
        node_log.decision_output_offset = 0
    node_log.script_stdout = outcome.script_stdout
    node_log.script_exit_code = outcome.script_exit_code
    node_log.error_message = None if succeeded else outcome.error_message
    node_log.status = NodeLogStatus.SUCCESS if succeeded else NodeLogStatus.FAILED
    record_turn_route(node_log, outcome.route)


def record_activity_expected(node_log: NodeLog, session: ClaudeCodeSession | None) -> None:
    if session is not None:
        node_log.activity_expected_events = session.activity_expected_events(node_log.id)
