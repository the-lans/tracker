"""Выбор LLM-аккаунта для отдельной сессии чата."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from clients.cliproxy import open_cliproxy_client
from db.models.enums import LlmAccountStatus, NodeLogStatus
from db.models.llm import LlmAccount
from db.models.logs import NodeLog
from db.models.users import User
from services.account_router import (
    ROUTE_LOCK_KEY,
    ROUTE_LOCK_TTL_SECONDS,
    ROUTE_LOCK_WAIT_SECONDS,
    _turn_route,
)
from services.ci_turn_gate import CI_KEY_TTL_SECONDS, reservation_key, reservations
from services.distributed_lock import wait_for_lock
from services.errors import ConflictError, ValidationError
from services.llm_account_choice import (
    AccountView,
    ChoiceRequest,
    LimitWait,
    LlmLimitWaitError,
    NoLlmAccountAvailableError,
    choose_account,
)
from services.llm_routing import TurnRoute
from services.llm_usage import refresh_account_usage
from services.system_settings import get_llm_week_threshold


async def choose_chat_route(
    db: AsyncSession,
    redis: Redis,
    *,
    user: User,
    generation_id: uuid.UUID,
    previous_id: uuid.UUID | None,
) -> TurnRoute:
    accounts = list(
        (
            await db.scalars(
                sa.select(LlmAccount)
                .where(
                    LlmAccount.created_by == user.id,
                    LlmAccount.status.in_((LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED)),
                    LlmAccount.default_model.is_not(None),
                    LlmAccount.cliproxy_credential.is_not(None),
                )
                .order_by(LlmAccount.switch_order)
            )
        ).all()
    )
    async with open_cliproxy_client() as proxy:
        credentials = {item.name: item for item in await proxy.list_credentials()}
        available = []
        for account in accounts:
            credential = credentials.get(account.cliproxy_credential or "")
            if credential is None or credential.disabled or credential.requires_sign_in:
                continue
            await refresh_account_usage(
                cliproxy=proxy,
                account=account,
                db_session=db,
                auth_index=credential.auth_index,
                now=datetime.now(UTC),
            )
            available.append(account.id)
        await db.commit()
    async with wait_for_lock(
        redis,
        ROUTE_LOCK_KEY.format(user_id=user.id),
        ttl_seconds=ROUTE_LOCK_TTL_SECONDS,
        wait_seconds=ROUTE_LOCK_WAIT_SECONDS,
    ) as acquired:
        if not acquired:
            raise ConflictError("Выбор LLM-аккаунта занят; повторите запрос")
        current = list(
            (
                await db.scalars(
                    sa.select(LlmAccount)
                    .where(
                        LlmAccount.id.in_(available),
                        LlmAccount.created_by == user.id,
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        counts = dict(
            (
                await db.execute(
                    sa.select(NodeLog.llm_account_id, sa.func.count(NodeLog.id))
                    .where(
                        NodeLog.status == NodeLogStatus.RUNNING,
                        NodeLog.llm_account_id.in_([item.id for item in current]),
                    )
                    .group_by(NodeLog.llm_account_id)
                )
            ).all()
        )
        reserved = await reservations(redis, user.id, exclude=generation_id)
        views = [
            AccountView(
                account,
                tasks=counts.get(account.id, 0) + reserved.get(account.id, 0),
                running_turns=counts.get(account.id, 0) + reserved.get(account.id, 0),
            )
            for account in current
        ]
        try:
            choice = choose_account(
                views,
                ChoiceRequest(
                    now=datetime.now(UTC),
                    threshold_pct=user.llm_switch_threshold_5h_pct,
                    week_threshold_pct=await get_llm_week_threshold(db),
                    current_id=previous_id,
                    start_id=user.chat_start_llm_account_id,
                    tasks_in_work=1 + sum(view.tasks for view in views),
                ),
            )
        except NoLlmAccountAvailableError as exc:
            raise ValidationError("Нет доступного LLM-аккаунта с моделью для чата") from exc
        if isinstance(choice, LimitWait):
            raise LlmLimitWaitError(choice.until)
        if choice.opens_window:
            choice.account.window_started_at = datetime.now(UTC)
            await db.commit()
        await redis.set(
            reservation_key(user.id, generation_id), str(choice.account.id), ex=CI_KEY_TTL_SECONDS
        )
        return _turn_route(choice.account, None, switch_reason=None)
