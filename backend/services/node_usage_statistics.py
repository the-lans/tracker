"""
Статистика запусков ноды с исключением неизвестного расхода из средних.
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import NodeLogStatus
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.tasks import Task
from db.models.users import User
from services.access import owner_filter
from services.token_usage_types import NodeUsageStatistics, TokenUsageSummary


async def node_usage_statistics(
    db: AsyncSession, node_id: uuid.UUID, user: User, *, task_id: uuid.UUID | None = None
) -> NodeUsageStatistics:
    usage = NodeLog.token_usage
    incoming, outgoing = usage["input_tokens"].as_integer(), usage["output_tokens"].as_integer()
    cost = usage["cost_usd"].as_string().cast(sa.Numeric(24, 10))
    turns = usage["turns"].as_integer()
    measured = sa.and_(turns > 0, usage["measured_turns"].as_integer() == turns)
    priced = sa.and_(turns > 0, usage["priced_turns"].as_integer() == turns)
    relevant_nodes = sa.select(Node.id).where(
        sa.or_(Node.id == node_id, Node.library_node_id == node_id)
    )
    query = (
        sa.select(
            sa.func.count().label("runs"),
            sa.func.count()
            .filter(NodeLog.status == NodeLogStatus.SUCCESS)
            .label("successful_runs"),
            sa.func.count().filter(NodeLog.status == NodeLogStatus.FAILED).label("failed_runs"),
            sa.func.count().filter(measured).label("measured_runs"),
            sa.func.count().filter(priced).label("priced_runs"),
            sa.func.sum(incoming).label("input_tokens"),
            sa.func.sum(outgoing).label("output_tokens"),
            sa.func.sum(cost).label("cost_usd"),
            sa.func.avg(incoming).filter(measured).label("average_input_tokens"),
            sa.func.avg(outgoing).filter(measured).label("average_output_tokens"),
            sa.func.avg(cost).filter(priced).label("average_cost_usd"),
            *(
                sa.func.sum(usage[key].as_integer()).label(key)
                for key in (
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "reasoning_tokens",
                    "turns",
                    "measured_turns",
                    "priced_turns",
                )
            ),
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
    row = (await db.execute(query)).mappings().one()
    totals = TokenUsageSummary.model_validate(
        {
            key: row[key] if key in {"input_tokens", "output_tokens", "cost_usd"} else row[key] or 0
            for key in (
                "input_tokens",
                "output_tokens",
                "cost_usd",
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
                "turns",
                "measured_turns",
                "priced_turns",
            )
        }
    )
    return NodeUsageStatistics(
        totals=totals,
        **{
            key: row[key]
            for key in (
                "runs",
                "successful_runs",
                "failed_runs",
                "measured_runs",
                "priced_runs",
                "average_input_tokens",
                "average_output_tokens",
                "average_cost_usd",
            )
        },
    )
