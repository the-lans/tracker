"""Статистика ноды: единая оценка стоимости с карточками запусков."""

from __future__ import annotations

import uuid
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import NodeLogStatus
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.tasks import Task
from db.models.users import User
from services.access import owner_filter
from services.token_usage_types import NodeUsageStatistics, TokenUsageSummary, with_text_cost


async def node_usage_statistics(
    db: AsyncSession, node_id: uuid.UUID, user: User, *, task_id: uuid.UUID | None = None
) -> NodeUsageStatistics:
    usage = NodeLog.token_usage
    # Тексты нужны лишь для старых записей без цены и счётчиков. Обычная
    # статистика не выгружает полные промпты и ответы из истории.
    needs_text = sa.and_(
        usage["cost_usd"].as_string().is_(None),
        usage["input_tokens"].as_integer().is_(None),
        usage["output_tokens"].as_integer().is_(None),
        sa.func.coalesce(usage["cache_read_tokens"].as_integer(), 0) == 0,
        sa.func.coalesce(usage["cache_write_tokens"].as_integer(), 0) == 0,
    )
    relevant_nodes = sa.select(Node.id).where(
        sa.or_(Node.id == node_id, Node.library_node_id == node_id)
    )
    query = (
        sa.select(
            NodeLog.status,
            usage,
            sa.case((needs_text, NodeLog.rendered_prompt)),
            sa.case((needs_text, NodeLog.llm_output_text)),
            NodeLog.llm_model,
        )
        .join(Task, Task.id == NodeLog.task_id)
        .where(
            NodeLog.node_id.in_(relevant_nodes),
            NodeLog.started_at.is_not(None),
            owner_filter(Task.created_by, user),
        )
    )
    if task_id is not None:
        query = query.where(NodeLog.task_id == task_id)
    stats = NodeUsageStatistics()
    measured_input, measured_output = 0, 0
    input_runs, output_runs = 0, 0
    # Один потоковый запрос: единый снимок БД и ограниченное потребление памяти.
    rows = await db.stream(query.execution_options(yield_per=100))
    try:
        async for status, raw, prompt, output, model in rows:
            stats.runs += 1
            stats.successful_runs += int(status == NodeLogStatus.SUCCESS)
            stats.failed_runs += int(status == NodeLogStatus.FAILED)
            summary = TokenUsageSummary.model_validate(raw) if raw is not None else None
            summary = with_text_cost(summary, prompt, output, model)
            if summary is None:
                continue
            totals = stats.totals
            if summary.input_tokens is not None:
                totals.input_tokens = (totals.input_tokens or 0) + summary.input_tokens
            if summary.output_tokens is not None:
                totals.output_tokens = (totals.output_tokens or 0) + summary.output_tokens
            for key in (
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
                "turns",
                "measured_turns",
                "priced_turns",
            ):
                setattr(totals, key, getattr(totals, key) + getattr(summary, key))
            if summary.turns > 0 and summary.measured_turns == summary.turns:
                stats.measured_runs += 1
                if summary.input_tokens is not None:
                    measured_input += summary.input_tokens
                    input_runs += 1
                if summary.output_tokens is not None:
                    measured_output += summary.output_tokens
                    output_runs += 1
            if summary.cost_usd is not None:
                stats.priced_runs += 1
                totals.cost_usd = (totals.cost_usd or Decimal(0)) + summary.cost_usd
    finally:
        await rows.close()
    stats.average_input_tokens = measured_input / input_runs if input_runs else None
    stats.average_output_tokens = measured_output / output_runs if output_runs else None
    if stats.priced_runs and stats.totals.cost_usd is not None:
        stats.average_cost_usd = stats.totals.cost_usd / stats.priced_runs
    return stats
