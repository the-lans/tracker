"""
Расход попыток, автоплана и статистика с разграничением доступа.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.enums import NodeLogStatus, NodeLogTriggerType, NodeType
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.token_usage import TokenUsageEvent
from db.models.users import User
from services.node_usage_statistics import node_usage_statistics
from services.token_pricing import PRICE_CATALOG
from services.token_usage import store_usage
from services.token_usage_types import TokenMeasurement, TokenUsageSummary
from tests.factories import make_pipeline, make_task, make_user


async def setup_log(
    db: AsyncSession,
    user: User,
    *,
    node: Node | None = None,
    status: NodeLogStatus = NodeLogStatus.SUCCESS,
) -> tuple[Node, NodeLog]:
    if node is None:
        node = Node(
            name="Проверка",
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="Проверить",
            is_library_item=True,
            created_by=user.id,
        )
        db.add(node)
        await db.flush()
    task = await make_task(db, created_by=user.id)
    log = NodeLog(
        task_id=task.id,
        node_id=node.id,
        trigger_type=NodeLogTriggerType.PIPELINE,
        status=status,
        started_at=datetime.now(UTC),
        attempt_number=1,
    )
    db.add(log)
    await db.commit()
    return node, log


def part(incoming: int | None = 1000, cost: str | None = "0.01") -> TokenMeasurement:
    return TokenMeasurement(
        model="claude-sonnet-4-5",
        provider="anthropic",
        input_tokens=incoming,
        output_tokens=100 if incoming is not None else None,
        cost_usd=Decimal(cost) if cost else None,
    )


class TestTokenUsage:
    async def test_repeated_delivery_and_two_plan_turns(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        _, log = await setup_log(db_session, current_user)
        request_id = uuid.uuid4()
        for _ in range(2):
            await store_usage(db_session, request_id=request_id, parts=[part()], node_log_id=log.id)
        await store_usage(
            db_session, request_id=uuid.uuid4(), parts=[part(500, "0.02")], node_log_id=log.id
        )
        await db_session.refresh(log)
        assert log.token_usage is not None
        assert log.token_usage["input_tokens"] == 1500
        assert log.token_usage["turns"] == 2
        assert Decimal(log.token_usage["cost_usd"]) == Decimal("0.03")
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(TokenUsageEvent)) == 2

    async def test_unknown_usage_remains_partial(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        _, log = await setup_log(db_session, current_user)
        await store_usage(db_session, request_id=uuid.uuid4(), parts=[part()], node_log_id=log.id)
        await store_usage(
            db_session, request_id=uuid.uuid4(), parts=[part(None, None)], node_log_id=log.id
        )
        await db_session.refresh(log)
        assert log.token_usage and log.token_usage["input_tokens"] == 1000
        assert log.token_usage["turns"] == 2 and log.token_usage["measured_turns"] == 1

    async def test_statistics_scope(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        node, first = await setup_log(db_session, current_user)
        _, retry = await setup_log(db_session, current_user, node=node, status=NodeLogStatus.FAILED)
        await setup_log(db_session, current_user, node=node)
        await setup_log(db_session, await make_user(db_session), node=node)
        for log, incoming in [(first, 1000), (retry, 500)]:
            await store_usage(
                db_session, request_id=uuid.uuid4(), parts=[part(incoming)], node_log_id=log.id
            )
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert (stats.runs, stats.measured_runs, stats.priced_runs) == (3, 2, 2)
        assert stats.successful_runs == 2 and stats.failed_runs == 1
        assert stats.average_input_tokens == 750
        assert stats.average_cost_usd == Decimal("0.01")
        assert stats.totals.input_tokens == 1500
        scoped = await node_usage_statistics(
            db_session, node.id, current_user, task_id=first.task_id
        )
        assert scoped.runs == 1 and scoped.totals.input_tokens == 1000

    async def test_api_ownership(
        self,
        *,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        node, log = await setup_log(db_session, current_user)
        response = await authed_client.get(
            f"/nodes/{node.id}/usage", params={"task_id": str(log.task_id)}
        )
        assert response.status_code == 200, response.text
        data: dict[str, Any] = response.json()
        assert data["all_time"]["runs"] == data["task"]["runs"] == 1
        assert data["all_time"]["totals"]["cost_usd"] is None
        other, other_log = await setup_log(db_session, await make_user(db_session))
        assert (await authed_client.get(f"/nodes/{other.id}/usage")).status_code == 404
        assert (
            await authed_client.get(
                f"/nodes/{node.id}/usage", params={"task_id": str(other_log.task_id)}
            )
        ).status_code == 404

    async def test_history_returns_token_summary(
        self,
        *,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        _, log = await setup_log(db_session, current_user)
        await store_usage(db_session, request_id=uuid.uuid4(), parts=[part()], node_log_id=log.id)
        response = await authed_client.get(f"/tasks/{log.task_id}/node-logs")
        assert response.status_code == 200, response.text
        assert response.json()[0]["token_usage"]["input_tokens"] == 1000

    async def test_chat_usage(
        self, *, authed_client: AsyncClient, db_session: AsyncSession, current_user: User
    ) -> None:
        chat = Chat(user_id=current_user.id, title="Обсуждение")
        db_session.add(chat)
        await db_session.flush()
        message = ChatMessage(chat_id=chat.id, content="Ответ", author="llm")
        db_session.add(message)
        await db_session.commit()
        await store_usage(
            db_session, request_id=uuid.uuid4(), parts=[part()], chat_message_id=message.id
        )
        await db_session.refresh(message)
        assert message.token_usage and message.token_usage["input_tokens"] == 1000
        response = await authed_client.get(f"/chats/{chat.id}/messages")
        assert response.status_code == 200, response.text
        assert Decimal(response.json()[0]["token_usage"]["cost_usd"]) == Decimal("0.01")
        node, _ = await setup_log(db_session, current_user)
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert stats.totals.cost_usd is None

    async def test_library_statistics_include_copies(
        self, *, db_session: AsyncSession, current_user: User
    ) -> None:
        library, first = await setup_log(db_session, current_user)
        pipeline = await make_pipeline(db_session, created_by=current_user.id)
        copied = Node(
            name="Копия",
            node_type=NodeType.PLAIN_PROMPT,
            prompt_template="Проверить",
            library_node_id=library.id,
            pipeline_id=pipeline.id,
            is_library_item=False,
            created_by=current_user.id,
        )
        db_session.add(copied)
        await db_session.flush()
        _, second = await setup_log(db_session, current_user, node=copied)
        for log in (first, second):
            await store_usage(
                db_session, request_id=uuid.uuid4(), parts=[part()], node_log_id=log.id
            )
        stats = await node_usage_statistics(db_session, library.id, current_user)
        assert stats.runs == 2 and stats.totals.input_tokens == 2000


class TestLegacyCostEstimation:
    async def test_old_unpriced_run_gets_cost_and_average(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        node, log = await setup_log(db_session, current_user)
        log.llm_model = "custom-model"
        log.token_usage = {
            "input_tokens": 1000,
            "output_tokens": 100,
            "cost_usd": None,
            "turns": 1,
            "measured_turns": 1,
            "priced_turns": 0,
            "models": ["custom-model"],
        }
        await db_session.commit()
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert stats.totals.cost_usd is not None and stats.totals.cost_usd > 0
        assert stats.average_cost_usd == stats.totals.cost_usd
        assert stats.priced_runs == 1
        assert log.token_usage["cost_usd"] is None

    async def test_legacy_text_only_run_gets_estimate(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        node, log = await setup_log(db_session, current_user)
        log.rendered_prompt = "Проверь задачу"
        log.llm_output_text = "Задача проверена, ошибок нет."
        log.llm_model = "custom-model"
        await db_session.commit()
        response = await authed_client.get(f"/tasks/{log.task_id}/node-logs")
        assert response.status_code == 200
        estimated = response.json()[0]["token_usage"]
        assert estimated["cost_source"] == "text_estimate" and Decimal(estimated["cost_usd"]) > 0
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert stats.totals.cost_usd is not None and stats.totals.cost_usd > 0
        assert abs(stats.totals.cost_usd - Decimal(estimated["cost_usd"])) < Decimal("0.000000001")

    async def test_legacy_discussion_estimate_does_not_price_slack_messages(
        self, db_session: AsyncSession, current_user: User, authed_client: AsyncClient
    ) -> None:
        chat = Chat(user_id=current_user.id, title="Проверка")
        db_session.add(chat)
        await db_session.flush()
        local = ChatMessage(
            chat_id=chat.id, author="Я", local_prompt="Проверь", content="Проверено", attachments=[]
        )
        slack = ChatMessage(chat_id=chat.id, author="Коллега", content="Спасибо", attachments=[])
        db_session.add_all([local, slack])
        await db_session.commit()
        response = await authed_client.get(f"/chats/{chat.id}/messages")
        assert response.status_code == 200
        rows = {item["id"]: item for item in response.json()}
        assert Decimal(rows[str(local.id)]["token_usage"]["cost_usd"]) > 0
        assert rows[str(slack.id)]["token_usage"] is None

    @pytest.mark.parametrize("suffix", ["", "-extra", "-20261222"])
    async def test_sql_statistics_agree_with_price_resolver(
        self, db_session: AsyncSession, current_user: User, suffix: str
    ) -> None:

        model = "provider/" + next(iter(PRICE_CATALOG["models"])) + suffix
        node, log = await setup_log(db_session, current_user)
        log.llm_model = model
        log.token_usage = {
            "input_tokens": 1000,
            "output_tokens": 100,
            "cost_usd": None,
            "turns": 1,
            "measured_turns": 1,
            "priced_turns": 0,
            "models": [model],
        }
        await db_session.commit()
        expected = TokenMeasurement(
            model=model, provider="unknown", input_tokens=1000, output_tokens=100
        ).cost_usd
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert expected is not None and stats.totals.cost_usd is not None
        assert abs(expected - stats.totals.cost_usd) < Decimal("0.000000001")

    async def test_multiple_models_use_same_price_in_card_totals_and_average(
        self,
        db_session: AsyncSession,
        current_user: User,
        authed_client: AsyncClient,
    ) -> None:

        models = PRICE_CATALOG["models"]
        first = next(iter(models))
        second = next(name for name, rates in models.items() if rates[0] != models[first][0])
        parts = [
            {
                "model": first,
                "provider": "anthropic",
                "input_tokens": 1000,
                "output_tokens": 100,
                "cost_usd": "0.37",
                "cost_source": "sdk",
            },
            {
                "model": second,
                "provider": "anthropic",
                "input_tokens": 1000,
                "output_tokens": 100,
                "cost_usd": None,
            },
        ]
        raw = {
            "input_tokens": 2000,
            "output_tokens": 200,
            "cost_usd": None,
            "turns": 1,
            "measured_turns": 1,
            "priced_turns": 0,
            "models": [first, second],
            "by_model": parts,
        }
        node, log = await setup_log(db_session, current_user)
        log.token_usage = raw
        await db_session.commit()
        expected = TokenUsageSummary.model_validate(raw).cost_usd
        assert expected is not None and expected > Decimal("0.37")
        response = await authed_client.get(f"/tasks/{log.task_id}/node-logs")
        assert response.status_code == 200
        assert Decimal(response.json()[0]["token_usage"]["cost_usd"]) == expected
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert stats.totals.cost_usd == stats.average_cost_usd == expected
        assert stats.priced_runs == 1
        _, recorded = await setup_log(db_session, current_user, node=node)
        recorded.token_usage = {**raw, "cost_usd": "7.25", "priced_turns": 1, "cost_source": "sdk"}
        await db_session.commit()
        stats = await node_usage_statistics(db_session, node.id, current_user)
        assert stats.totals.cost_usd == expected + Decimal("7.25")
        assert stats.average_cost_usd == (expected + Decimal("7.25")) / 2
        assert stats.priced_runs == 2
        await db_session.refresh(log)
        assert log.token_usage is not None and log.token_usage["cost_usd"] is None
