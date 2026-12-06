"""
Ограниченный журнал хода: запись предшествует уведомлению через Redis.

Считаем UTF-8 компактного JSON payload (ensure_ascii=False, separators=(',', ':')).
80% бюджета доступны подробностям, оставшиеся 20% — кратким событиям.
Счётчик и последовательности сериализуются блокировкой одной строки, без SUM на запись.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.activity import AgentActivityEvent, AgentActivityJournal, AgentActivityUsage
from db.models.chat_activity import ChatActivityJournal
from db.models.enums import NodeLogStatus
from db.models.logs import NodeLog
from db.models.settings import (
    DEFAULT_AGENT_ACTIVITY_LIMIT_MB,
    SYSTEM_SETTINGS_ROW_ID,
    SystemSettings,
)

MB = 1024 * 1024
USAGE_ROW_ID = 1
DETAIL_BUDGET_NUMERATOR = 4
DETAIL_BUDGET_DENOMINATOR = 5
PAGE_SIZE = 200
CLEANUP_BATCH = 32
TERMINAL = (NodeLogStatus.SUCCESS, NodeLogStatus.FAILED, NodeLogStatus.STOPPED)


def payload_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


async def usage_lock(db: AsyncSession) -> AgentActivityUsage:
    await db.execute(
        insert(AgentActivityUsage).values(id=USAGE_ROW_ID, payload_bytes=0).on_conflict_do_nothing()
    )
    return (
        await db.execute(
            sa.select(AgentActivityUsage)
            .where(
                AgentActivityUsage.id == USAGE_ROW_ID,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def budget_bytes(db: AsyncSession) -> int:
    value = await db.scalar(
        sa.select(SystemSettings.agent_activity_limit_mb).where(
            SystemSettings.id == SYSTEM_SETTINGS_ROW_ID,
        )
    )
    return (value if value is not None else DEFAULT_AGENT_ACTIVITY_LIMIT_MB) * MB


async def _prune(
    db: AsyncSession,
    usage: AgentActivityUsage,
    target: int,
    *,
    exclude: uuid.UUID | None = None,
) -> int:
    if usage.payload_bytes <= target:
        return 0
    journals = (
        await db.scalars(
            sa.select(AgentActivityJournal)
            .join(
                NodeLog,
                NodeLog.id == AgentActivityJournal.node_log_id,
            )
            .where(
                sa.or_(
                    NodeLog.status.in_((NodeLogStatus.FAILED, NodeLogStatus.STOPPED)),
                    sa.and_(
                        NodeLog.status == NodeLogStatus.SUCCESS,
                        sa.or_(
                            NodeLog.llm_output_text.is_not(None),
                            NodeLog.activity_expected_events.is_not(None),
                        ),
                    ),
                ),
                AgentActivityJournal.payload_bytes > 0,
                AgentActivityJournal.node_log_id != exclude if exclude else sa.true(),
            )
            .order_by(
                AgentActivityJournal.created_at,
                AgentActivityJournal.node_log_id,
            )
            .limit(CLEANUP_BATCH)
        )
    ).all()
    count = 0
    for journal in journals:
        if usage.payload_bytes <= target:
            break
        await db.execute(
            sa.delete(AgentActivityEvent).where(
                AgentActivityEvent.node_log_id == journal.node_log_id,
            )
        )
        usage.payload_bytes -= journal.payload_bytes
        journal.payload_bytes = 0
        journal.deleted = True
        count += 1
    # Поздний импорт разрывает цикл двух хранилищ с общим бюджетом.
    from services.chat_activity import prune_chat_activity

    return count + await prune_chat_activity(db, usage, target)


async def cleanup_activity(db: AsyncSession) -> int:
    usage = await usage_lock(db)
    # Редкий пересчёт восстанавливает счётчик и после штатного удаления самих node_logs.
    usage.payload_bytes = int(
        await db.scalar(
            sa.select(
                sa.func.coalesce(sa.func.sum(AgentActivityJournal.payload_bytes), 0),
            )
        )
        or 0
    )
    usage.payload_bytes += int(
        await db.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(ChatActivityJournal.payload_bytes), 0))
        )
        or 0
    )
    count = await _prune(db, usage, await budget_bytes(db))
    await db.commit()
    return count


async def append_activity(
    db: AsyncSession,
    *,
    node_log_id: uuid.UUID,
    task_id: uuid.UUID,
    events: list[dict[str, Any]],
) -> int:
    usage = await usage_lock(db)
    node = await db.get(NodeLog, node_log_id)
    if node is None or node.task_id != task_id:
        return 0
    journal = await db.get(AgentActivityJournal, node_log_id)
    if journal is None:
        journal = AgentActivityJournal(
            node_log_id=node_log_id,
            task_id=task_id,
            processed_events=0,
            last_sequence=0,
            payload_bytes=0,
            truncated=False,
            deleted=False,
        )
        db.add(journal)
        await db.flush()
    if journal.deleted:
        return journal.last_sequence
    budget = await budget_bytes(db)
    existing = set(
        await db.scalars(
            sa.select(AgentActivityEvent.event_key).where(
                AgentActivityEvent.node_log_id == node_log_id,
                AgentActivityEvent.event_key.in_([f"{e['kind']}:{e['event_id']}" for e in events]),
            )
        )
    )
    journal.processed_events += len(events)
    fresh = _fresh_events(events, existing)
    if fresh:
        # Текущий журнал никогда не удаляется из-под дописывающего обработчика.
        await _prune(
            db,
            usage,
            max(0, budget - sum(payload_size(e) for e in fresh)),
            exclude=node_log_id,
        )
    for event in fresh:
        event_key = f"{event['kind']}:{event['event_id']}"
        payload = dict(event)
        if payload.get("details_truncated"):
            journal.truncated = True
        payload.setdefault("timestamp", datetime.now(UTC).isoformat())
        size = payload_size(payload)
        if (
            usage.payload_bytes + size
            > budget * DETAIL_BUDGET_NUMERATOR // DETAIL_BUDGET_DENOMINATOR
        ):
            # Тексты и аргументы — подробности; метаданные операций остаются в резерве.
            payload.pop("details", None)
            if payload.get("kind") in {"text", "thinking"}:
                journal.truncated = True
                continue
            if payload != {**event, "timestamp": payload["timestamp"]}:
                journal.truncated = True
            size = payload_size(payload)
        if usage.payload_bytes + size > budget:
            journal.truncated = True
            continue
        journal.last_sequence += 1
        db.add(
            AgentActivityEvent(
                node_log_id=node_log_id,
                sequence=journal.last_sequence,
                event_key=event_key,
                payload=payload,
                payload_bytes=size,
            )
        )
        journal.payload_bytes += size
        usage.payload_bytes += size
    await db.commit()
    return journal.last_sequence


async def read_activity(
    db: AsyncSession,
    *,
    node: NodeLog,
    after: int,
) -> dict[str, Any]:
    journal = await db.get(AgentActivityJournal, node.id)
    rows = (
        await db.scalars(
            sa.select(AgentActivityEvent)
            .where(
                AgentActivityEvent.node_log_id == node.id,
                AgentActivityEvent.sequence > after,
            )
            .order_by(AgentActivityEvent.sequence)
            .limit(PAGE_SIZE + 1)
        )
    ).all()
    page = rows[:PAGE_SIZE]
    # Принятие плана может выставить success до окончания SDK. Итоговый
    # llm_output_text фиксируется оркестратором только после завершения хода.
    effective_status = (
        NodeLogStatus.RUNNING
        if journal
        and node.status is NodeLogStatus.SUCCESS
        and node.llm_output_text is None
        and node.activity_expected_events is None
        else node.status
    )
    last_kind = None
    if journal and effective_status in TERMINAL and not journal.deleted:
        last_payload = await db.scalar(
            sa.select(AgentActivityEvent.payload).where(
                AgentActivityEvent.node_log_id == node.id,
                AgentActivityEvent.sequence == journal.last_sequence,
            )
        )
        last_kind = last_payload.get("kind") if last_payload else None
    return {
        "node_log_id": str(node.id),
        "node_status": effective_status.value,
        "state": "absent" if journal is None else "deleted" if journal.deleted else "available",
        "truncated": bool(
            (journal is None and node.activity_expected_events)
            or journal
            and (
                journal.truncated
                or (
                    node.activity_expected_events is not None
                    and journal.processed_events != node.activity_expected_events
                )
                or (
                    effective_status in TERMINAL and not journal.deleted and last_kind != "turn_end"
                )
            )
        ),
        "last_sequence": journal.last_sequence if journal else 0,
        "next_after": page[-1].sequence if page else after,
        "has_more": len(rows) > PAGE_SIZE,
        "events": [{"sequence": row.sequence, **row.payload} for row in page],
    }


def _fresh_events(
    events: list[dict[str, Any]],
    existing: set[str],
) -> list[dict[str, Any]]:
    fresh: list[dict[str, Any]] = []
    for event in events:
        key = f"{event['kind']}:{event['event_id']}"
        if key not in existing:
            existing.add(key)
            payload = dict(event)
            payload.setdefault("timestamp", datetime.now(UTC).isoformat())
            fresh.append(payload)
    return fresh
