"""
Идемпотентная запись расхода и накопление статистики одной реплики.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app_logging.config import get_logger
from clients.agent_types import TurnPayload
from db.models.chats import ChatMessage
from db.models.logs import NodeLog
from db.models.token_usage import TokenUsageEvent
from db.session import async_session_factory
from services.token_measurement import measurements
from services.token_usage_types import TokenMeasurement, TokenUsageSummary

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from services.llm_routing import TurnRoute
    from services.plan_mode import ActiveNodeContext

logger = get_logger("token_usage")
USAGE_STORE_ATTEMPTS = 3
USAGE_RETRY_DELAY_SECONDS = 0.1


def sum_known[T: (int, Decimal)](values: list[T | None]) -> T | None:
    known = [value for value in values if value is not None]
    return cast(T, sum(known)) if known else None


def summarize(rows: list[tuple[uuid.UUID, dict[str, Any]]]) -> TokenUsageSummary:
    items = [TokenMeasurement.model_validate(data) for _, data in rows]
    requests: dict[uuid.UUID, list[TokenMeasurement]] = defaultdict(list)
    for (identifier, _), item in zip(rows, items, strict=True):
        requests[identifier].append(item)
    by_model: dict[str, list[TokenMeasurement]] = defaultdict(list)
    for item in items:
        by_model[item.model].append(item)
    return TokenUsageSummary(
        input_tokens=sum_known([item.input_tokens for item in items]),
        output_tokens=sum_known([item.output_tokens for item in items]),
        cache_read_tokens=sum(item.cache_read_tokens for item in items),
        cache_write_tokens=sum(item.cache_write_tokens for item in items),
        reasoning_tokens=sum(item.reasoning_tokens for item in items),
        cost_usd=sum_known([item.cost_usd for item in items]),
        turns=len(requests),
        measured_turns=sum(
            all(x.input_tokens is not None and x.output_tokens is not None for x in group)
            for group in requests.values()
        ),
        priced_turns=sum(all(x.cost_usd is not None for x in group) for group in requests.values()),
        models=sorted(by_model),
        pricing_versions=sorted({x.pricing_version for x in items if x.pricing_version}),
        by_model=[
            TokenMeasurement(
                model=model,
                provider=group[0].provider,
                input_tokens=sum_known([x.input_tokens for x in group]),
                output_tokens=sum_known([x.output_tokens for x in group]),
                cache_read_tokens=sum(x.cache_read_tokens for x in group),
                cache_write_tokens=sum(x.cache_write_tokens for x in group),
                reasoning_tokens=sum(x.reasoning_tokens for x in group),
                cost_usd=sum_known([x.cost_usd for x in group]),
            )
            for model, group in sorted(by_model.items())
        ],
    )


async def store_usage(
    db: AsyncSession,
    *,
    request_id: uuid.UUID,
    parts: list[TokenMeasurement],
    node_log_id: uuid.UUID | None = None,
    chat_message_id: uuid.UUID | None = None,
) -> None:
    parent_type = NodeLog if node_log_id else ChatMessage
    parent_id = node_log_id or chat_message_id
    parent = cast(
        NodeLog | ChatMessage | None,
        await db.scalar(
            sa.select(parent_type).where(parent_type.id == parent_id).with_for_update()
        ),
    )
    if parent is None:
        return
    for part in parts:
        await db.execute(
            insert(TokenUsageEvent)
            .values(
                id=uuid.uuid4(),
                request_id=request_id,
                node_log_id=node_log_id,
                chat_message_id=chat_message_id,
                model=part.model,
                provider=part.provider,
                measurement=part.model_dump(mode="json"),
            )
            .on_conflict_do_nothing(constraint="uq_token_usage_request_model")
        )
    condition = (
        TokenUsageEvent.node_log_id == node_log_id
        if node_log_id
        else TokenUsageEvent.chat_message_id == chat_message_id
    )
    rows = (
        await db.execute(
            sa.select(TokenUsageEvent.request_id, TokenUsageEvent.measurement).where(condition)
        )
    ).all()
    parent.token_usage = summarize([(identifier, data) for identifier, data in rows]).model_dump(
        mode="json"
    )
    await db.commit()


class UsageRecorder:
    def __init__(
        self, context: ActiveNodeContext | None = None, *, chat_message_id: uuid.UUID | None = None
    ) -> None:
        self.context, self.chat_message_id = context, chat_message_id

    async def __call__(self, payload: TurnPayload, route: TurnRoute | None) -> None:
        node_log_id = self.context.node_log_id if self.context else None
        if node_log_id is None and self.chat_message_id is None:
            return
        request_id = uuid.uuid4()
        parts = measurements(payload, route)
        for attempt in range(USAGE_STORE_ATTEMPTS):
            try:
                async with async_session_factory() as db:
                    await store_usage(
                        db,
                        request_id=request_id,
                        parts=parts,
                        node_log_id=node_log_id,
                        chat_message_id=self.chat_message_id,
                    )
                return
            except SQLAlchemyError:
                if attempt + 1 < USAGE_STORE_ATTEMPTS:
                    await asyncio.sleep(USAGE_RETRY_DELAY_SECONDS * (attempt + 1))
        logger.error(
            "token_usage_not_saved",
            node_log_id=str(node_log_id),
            chat_message_id=str(self.chat_message_id),
            request_id=str(request_id),
        )
