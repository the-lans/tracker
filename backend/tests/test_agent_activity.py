"""
Контракт журнала: изоляция попыток, бюджет, восстановление и безопасность.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
from claude_agent_sdk import (
    AssistantMessage,
    Message,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.base import Base
from db.models.activity import AgentActivityEvent, AgentActivityJournal, AgentActivityUsage
from db.models.enums import NodeLogStatus, NodeLogTriggerType, NodeType, TaskStatus
from db.models.logs import NodeLog
from db.models.users import User
from services import activity_stream, agent_activity
from services.activity_stream import (
    DETAIL_BYTES,
    QUEUE_LIMIT,
    QUEUED_DETAILS_BYTES,
    ActivityPublisher,
    safe_details,
    safe_text,
)
from services.agent_activity import append_activity, cleanup_activity, payload_size, read_activity
from services.log_rotation import rotate_node_logs
from services.node_runs import apply_node_outcome, mark_node_log_stopped
from services.nodes.dispatch import NodeExecutionOutcome, execute_llm_node_with_timeout
from services.plan_mode import ActiveNodeContext
from tests.factories import make_task
from tests.fakes import FakeClaudeAgentClient, make_result_message


async def make_node_log(db: AsyncSession, *, task_id: uuid.UUID, **fields: Any) -> NodeLog:
    node = NodeLog(task_id=task_id, trigger_type=NodeLogTriggerType.FREEFORM_MANUAL, **fields)
    db.add(node)
    await db.flush()
    return node


def event(number: int, *, details: str = "Данные", kind: str = "tool_start") -> dict[str, Any]:
    return {"kind": kind, "event_id": str(number), "summary": "Read", "details": details}


class TestActivityStorage:
    async def test_pagination_and_dedup(self, db_session: AsyncSession) -> None:
        task = await make_task(db_session)
        first = await make_node_log(db_session, task_id=task.id)
        second = await make_node_log(db_session, task_id=task.id, attempt_number=2)
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=first.id,
            events=[event(i) for i in range(205)],
        )
        await append_activity(db_session, task_id=task.id, node_log_id=first.id, events=[event(0)])
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=second.id,
            events=[event(900)],
        )
        page = await read_activity(db_session, node=first, after=0)
        assert len(page["events"]) == 200 and page["has_more"]
        tail = await read_activity(db_session, node=first, after=page["next_after"])
        assert len(tail["events"]) == 5 and not tail["has_more"]
        assert tail["last_sequence"] == 205
        assert (await read_activity(db_session, node=second, after=0))["last_sequence"] == 1
        usage = await db_session.get(AgentActivityUsage, 1)
        total = await db_session.scalar(sa.select(sa.func.sum(AgentActivityEvent.payload_bytes)))
        assert usage is not None and usage.payload_bytes == total

    async def test_payload_bytes(self, db_session: AsyncSession) -> None:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id)
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=node.id,
            events=[event(1, details="Я🙂")],
        )
        row = (await db_session.scalars(sa.select(AgentActivityEvent))).one()
        assert row.payload_bytes == payload_size(row.payload)
        assert row.payload_bytes > len(
            json.dumps(row.payload, ensure_ascii=False, separators=(",", ":"))
        )

    async def test_active_reserve(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def budget(_db: AsyncSession) -> int:
            return 2000

        monkeypatch.setattr(agent_activity, "budget_bytes", budget)
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id, status=NodeLogStatus.RUNNING)
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=node.id,
            events=[event(i, details="я" * 500) for i in range(30)],
        )
        journal = await db_session.get(AgentActivityJournal, node.id)
        assert journal is not None and journal.truncated and not journal.deleted
        assert journal.payload_bytes <= 2000
        rows = (
            await db_session.scalars(
                sa.select(AgentActivityEvent).order_by(AgentActivityEvent.sequence)
            )
        ).all()
        assert any("details" in row.payload for row in rows)
        assert any("details" not in row.payload for row in rows)
        assert (await read_activity(db_session, node=node, after=0))["truncated"]
        assert await cleanup_activity(db_session) == 0

    async def test_oldest_cleanup(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        old = await make_node_log(
            db_session,
            task_id=task.id,
            status=NodeLogStatus.RUNNING,
            rendered_prompt="Промпт",
            llm_output_text="Итог",
        )
        active = await make_node_log(db_session, task_id=task.id, status=NodeLogStatus.RUNNING)
        for node in [old, active]:
            await append_activity(
                db_session,
                task_id=task.id,
                node_log_id=node.id,
                events=[event(1)],
            )
        old.status = NodeLogStatus.SUCCESS
        journal = await db_session.get(AgentActivityJournal, old.id)
        assert journal is not None
        journal.created_at = datetime.now(UTC) - timedelta(days=1)
        await db_session.commit()

        async def budget(_db: AsyncSession) -> int:
            return 1

        monkeypatch.setattr(agent_activity, "budget_bytes", budget)
        assert await cleanup_activity(db_session) == 1
        assert (await read_activity(db_session, node=old, after=0))["state"] == "deleted"
        assert (await read_activity(db_session, node=old, after=0))["events"] == []
        assert (await read_activity(db_session, node=active, after=0))["state"] == "available"
        assert old.llm_output_text == "Итог" and old.rendered_prompt == "Промпт"

    async def test_parallel_budget(
        self,
        scratch_database: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def budget(_db: AsyncSession) -> int:
            return 4096

        monkeypatch.setattr(agent_activity, "budget_bytes", budget)
        engine = create_async_engine(scratch_database)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with factory() as db:
                task = await make_task(db)
                node = await make_node_log(db, task_id=task.id, status=NodeLogStatus.RUNNING)
                await db.commit()
                task_id, node_id = task.id, node.id

            async def write(i: int) -> None:
                async with factory() as db:
                    await append_activity(
                        db,
                        task_id=task_id,
                        node_log_id=node_id,
                        events=[event(i, details="Я" * 400)],
                    )

            await asyncio.gather(*(write(i) for i in range(24)))
            async with factory() as db:
                usage = await db.get(AgentActivityUsage, 1)
                journal = await db.get(AgentActivityJournal, node_id)
                assert usage is not None and journal is not None
                assert usage.payload_bytes == journal.payload_bytes <= 4096
                sequences = (
                    await db.scalars(
                        sa.select(AgentActivityEvent.sequence).order_by(AgentActivityEvent.sequence)
                    )
                ).all()
                assert list(sequences) == list(range(1, journal.last_sequence + 1))
                assert journal.truncated
        finally:
            await engine.dispose()

    async def test_accepted_plan_cleanup(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        node = await make_node_log(
            db_session,
            task_id=task.id,
            status=NodeLogStatus.SUCCESS,
            llm_output_text=None,
        )
        await append_activity(db_session, task_id=task.id, node_log_id=node.id, events=[event(1)])

        async def budget(_db: AsyncSession) -> int:
            return 1

        monkeypatch.setattr(agent_activity, "budget_bytes", budget)
        assert await cleanup_activity(db_session) == 0
        response = await read_activity(db_session, node=node, after=0)
        assert response["state"] == "available" and response["node_status"] == "running"
        node.llm_output_text = "Итог после принятия плана"
        await db_session.commit()
        assert await cleanup_activity(db_session) == 1

    async def test_missing_events(self, db_session: AsyncSession) -> None:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id, status=NodeLogStatus.RUNNING)
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=node.id,
            events=[event(1, kind="turn_end")],
        )
        node.status = NodeLogStatus.SUCCESS
        node.llm_output_text = "Итог реализации"
        node.activity_expected_events = 3  # План записан, оба события реализации потеряны.
        await db_session.commit()
        assert (await read_activity(db_session, node=node, after=0))["truncated"]
        absent = await make_node_log(
            db_session,
            task_id=task.id,
            status=NodeLogStatus.SUCCESS,
            activity_expected_events=2,
        )
        assert (await read_activity(db_session, node=absent, after=0))["truncated"]
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=node.id,
            events=[event(2), event(3, kind="turn_end")],
        )
        assert not (await read_activity(db_session, node=node, after=0))["truncated"]

    async def test_stopped_plan(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id, status=NodeLogStatus.SUCCESS)
        mark_node_log_stopped(
            node,
            node_type=NodeType.PLAIN_PROMPT,
            claude_session=ClaudeCodeSession(client=FakeClaudeAgentClient(messages_per_query=[])),
        )
        await append_activity(
            db_session,
            task_id=task.id,
            node_log_id=node.id,
            events=[event(1, kind="turn_end")],
        )
        assert (await read_activity(db_session, node=node, after=0))["node_status"] == "stopped"

        async def tiny(_db: AsyncSession) -> int:
            return 1

        monkeypatch.setattr(agent_activity, "budget_bytes", tiny)
        assert await cleanup_activity(db_session) == 1

    async def test_age_rotation(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        task = await make_task(db_session, status=TaskStatus.DONE)
        node = await make_node_log(
            db_session,
            task_id=task.id,
            status=NodeLogStatus.SUCCESS,
            llm_output_text="Итог",
            started_at=datetime.now(UTC) - timedelta(days=100),
        )
        await append_activity(db_session, task_id=task.id, node_log_id=node.id, events=[event(1)])
        result = await rotate_node_logs(db_session, archive_root=tmp_path, now=datetime.now(UTC))
        assert result.deleted_count == 0
        assert (await read_activity(db_session, node=node, after=0))["events"]

        async def tiny(_db: AsyncSession) -> int:
            return 1

        monkeypatch.setattr(agent_activity, "budget_bytes", tiny)
        assert await cleanup_activity(db_session) == 1
        result = await rotate_node_logs(db_session, archive_root=tmp_path, now=datetime.now(UTC))
        assert result.deleted_count == 1

    async def test_duplicate_at_cap(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        old = await make_node_log(
            db_session,
            task_id=task.id,
            status=NodeLogStatus.SUCCESS,
            llm_output_text="Итог",
        )
        active = await make_node_log(db_session, task_id=task.id, status=NodeLogStatus.RUNNING)
        for node in [old, active]:
            await append_activity(
                db_session,
                task_id=task.id,
                node_log_id=node.id,
                events=[event(1)],
            )
        usage = await db_session.get(AgentActivityUsage, 1)
        assert usage is not None
        limit = usage.payload_bytes

        async def exact(_db: AsyncSession) -> int:
            return limit

        monkeypatch.setattr(agent_activity, "budget_bytes", exact)
        await append_activity(db_session, task_id=task.id, node_log_id=active.id, events=[event(1)])
        journal = await db_session.get(AgentActivityJournal, old.id)
        assert journal is not None and not journal.deleted
        assert usage.payload_bytes == limit
        current = await db_session.get(AgentActivityJournal, active.id)
        assert current is not None and current.processed_events == 2 and current.last_sequence == 1


class TestActivityDelivery:
    def test_redaction_and_clipping(self) -> None:
        details, clipped = safe_details(
            {
                "password": "hidden-pass",
                "nested": {"access_token": "hidden-token"},
                "stdout": 'password="hidden-inline" Bearer hidden-bearer fixed-secret',
                "key": (
                    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
                    "hidden-key\n-----END OPENSSH PRIVATE KEY-----"
                ),
            },
            ("fixed-secret",),
        )
        for secret in [
            "hidden-pass",
            "hidden-token",
            "hidden-inline",
            "hidden-bearer",
            "fixed-secret",
            "hidden-key",
        ]:
            assert secret not in details
        assert not clipped
        text, clipped = safe_details("🙂" * DETAIL_BYTES, ())
        assert clipped and len(text.encode()) <= DETAIL_BYTES

    async def test_masked_delivery(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id)
        await db_session.commit()
        context = ActiveNodeContext(node_log_id=node.id, task_id=task.id)

        @asynccontextmanager
        async def factory() -> AsyncIterator[AsyncSession]:
            yield db_session

        async def env(_db: AsyncSession, **_kwargs: Any) -> dict[str, str]:
            return {"SECRET": "sensitive-value"}

        monkeypatch.setattr(activity_stream, "async_session_factory", factory)
        monkeypatch.setattr(activity_stream, "resolve_task_env", env)
        notifications: list[str] = []

        class Redis:
            async def publish(self, _channel: str, payload: str) -> None:
                count = await db_session.scalar(
                    sa.select(sa.func.count()).select_from(AgentActivityEvent)
                )
                assert count is not None and count >= 1  # Запись уже зафиксирована до сигнала.
                notifications.append(payload)

        publisher = ActivityPublisher(cast(Any, Redis()), context)
        await publisher(event(1, details="result sensitive-value", kind="text"))
        await publisher.drain()
        row = (await db_session.scalars(sa.select(AgentActivityEvent))).one()
        assert row.payload["details"] == "result ***"
        assert json.loads(notifications[0])["type"] == "activity_changed"
        assert "sensitive-value" not in notifications[0]

        # Неизвестное значение распознаётся по имени поля в содержимом файла.
        await publisher(
            {**event(2), "tool_call_id": "secret-read", "details": {"file_path": "/tmp/.env.local"}}
        )
        await publisher(
            {
                **event(3, kind="tool_finish"),
                "tool_call_id": "secret-read",
                "details": "API_KEY=bare-unknown-secret",
            }
        )
        await publisher(
            {
                **event(4, kind="tool_finish"),
                "details": (
                    "postgresql://u:unknown-db-password@db/app\nAuthorization: Basic dTpwYXNz"
                ),
            }
        )
        await publisher.drain()
        response = await read_activity(db_session, node=node, after=0)
        stored = json.dumps(response, ensure_ascii=False)
        assert "bare-unknown-secret" not in stored
        assert "unknown-db-password" not in stored and "dTpwYXNz" not in stored

    @pytest.fixture
    async def writer(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[ActivityPublisher, NodeLog]:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id)
        await db_session.commit()

        @asynccontextmanager
        async def factory() -> AsyncIterator[AsyncSession]:
            yield db_session

        async def env(_db: AsyncSession, **_kwargs: Any) -> dict[str, str]:
            return {}

        class Redis:
            async def publish(self, _channel: str, _payload: str) -> None:
                pass

        monkeypatch.setattr(activity_stream, "async_session_factory", factory)
        monkeypatch.setattr(activity_stream, "resolve_task_env", env)
        return (
            ActivityPublisher(
                cast(Any, Redis()),
                ActiveNodeContext(node_log_id=node.id, task_id=task.id),
            ),
            node,
        )

    @pytest.mark.parametrize("loss", ["queue", "context", "write"])
    async def test_read_after_lost_start(
        self,
        writer: tuple[ActivityPublisher, NodeLog],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        loss: str,
        admin_client: AsyncClient,
    ) -> None:
        publisher, node = writer

        async def unavailable(*_args: Any, **_kwargs: Any) -> Any:
            raise TimeoutError()

        if loss == "queue":
            # Маленькая очередь воспроизводит потерю старта без долгой записи в БД.
            queue_limit = 2
            monkeypatch.setattr(activity_stream, "QUEUE_LIMIT", queue_limit)
            for number in range(queue_limit):
                await publisher(event(number, kind="text"))
        with monkeypatch.context() as failure:
            if loss == "context":
                failure.setattr(activity_stream, "resolve_task_env", unavailable)
            elif loss == "write":
                failure.setattr(activity_stream, "append_activity", unavailable)
            await publisher(
                {
                    **event(100),
                    "tool_call_id": "secret-read",
                    "details": {"file_path": "/tmp/.env"},
                }
            )
            await publisher.drain()
        await publisher(
            {
                **event(101, kind="tool_finish"),
                "tool_call_id": "secret-read",
                "details": "password=opaque-private-value\nBuild passed",
            }
        )
        await publisher.drain()
        response = await read_activity(db_session, node=node, after=0)
        assert not any(e["kind"] == "tool_start" for e in response["events"])
        assert response["events"][-1]["details"] == "password=***\nBuild passed"
        rows = (await db_session.scalars(sa.select(AgentActivityEvent))).all()
        assert "opaque-private-value" not in json.dumps([row.payload for row in rows])
        api_response = await admin_client.get(
            f"/tasks/{node.task_id}/node-logs/{node.id}/activity",
        )
        assert api_response.status_code == 200
        assert api_response.json()["events"][-1]["details"] == "password=***\nBuild passed"
        assert "opaque-private-value" not in api_response.text

    @pytest.mark.parametrize("source", ["unknown", "secret", "safe", "oversized", "missing"])
    @pytest.mark.parametrize("kind", ["tool_finish", "tool_progress"])
    async def test_tool_result_policy(
        self,
        writer: tuple[ActivityPublisher, NodeLog],
        db_session: AsyncSession,
        source: str,
        kind: str,
    ) -> None:
        publisher, node = writer
        if source != "unknown":
            details = {"file_path": "/tmp/.env" if source == "secret" else "README.md"}
            if source == "oversized":
                details["extra"] = "x" * QUEUED_DETAILS_BYTES
            start = {**event(100), "tool_call_id": "read", "details": details}
            if source == "missing":
                start.pop("details")
            await publisher(start)
        await publisher(
            {
                **event(101, kind=kind),
                "tool_call_id": "read",
                "details": "Содержимое файла",
            }
        )
        await publisher.drain()
        response = await read_activity(db_session, node=node, after=0)
        assert response["events"][-1]["details"] == "Содержимое файла"

    @pytest.mark.parametrize(
        "arguments",
        [
            {"command": 'cat "/tmp/.env"'},
            {"command": 'cat /tmp/.en""v'},
            {"command": 'cat "$ENV_FILE"'},
            {"command": 'cat "$(printf %s /tmp/.env)"'},
            {"command": "python -c 'print(open(chr(46)+chr(101)+chr(110)+chr(118)).read())'"},
            {"command": 'cat "/tmp/access.txt"'},
            {"command": "cat '/tmp/.env.local'"},
            {"command": "cat /tmp/.env; echo done"},
            {"command": "cat /tmp/.env|head"},
            {"command": "cat</tmp/.env"},
            {"command": 'cat "/tmp/.env"&&echo done'},
            {"arguments": [{"path": '/tmp/a"b/.env'}]},
        ],
    )
    async def test_quoted_secret_file(
        self,
        writer: tuple[ActivityPublisher, NodeLog],
        db_session: AsyncSession,
        admin_client: AsyncClient,
        arguments: dict[str, Any],
    ) -> None:
        publisher, node = writer
        await publisher(
            {
                **event(100),
                "tool_call_id": "read",
                "summary": "Bash",
                "details": arguments,
            }
        )
        await publisher(
            {
                **event(101, kind="tool_finish"),
                "tool_call_id": "read",
                "details": "DB_PASS=opaque-private-value",
            }
        )
        await publisher.drain()
        rows = (await db_session.scalars(sa.select(AgentActivityEvent))).all()
        assert len(rows) == 2
        assert json.loads(rows[0].payload["details"]) == arguments
        assert rows[-1].payload["details"] == "DB_PASS=***"
        response = await admin_client.get(
            f"/tasks/{node.task_id}/node-logs/{node.id}/activity",
        )
        assert response.status_code == 200
        assert response.json()["events"][-1]["details"] == "DB_PASS=***"
        assert "opaque-private-value" not in response.text

    @pytest.mark.parametrize("tool", ["Bash", "Agent", "Task", "mcp__server__execute"])
    @pytest.mark.parametrize("kind", ["tool_finish", "tool_progress"])
    async def test_masked_tool_details(
        self,
        writer: tuple[ActivityPublisher, NodeLog],
        db_session: AsyncSession,
        tool: str,
        kind: str,
    ) -> None:
        publisher, node = writer
        await publisher(
            {
                **event(100),
                "tool_call_id": "bash",
                "summary": tool,
                "status": "running",
                "details": {"command": 'cat "/tmp/README.md"'},
            }
        )
        await publisher(
            {
                **event(101, kind=kind),
                "tool_call_id": "bash",
                "status": "success",
                "details": "password=opaque-private-value\nBuild passed",
            }
        )
        await publisher.drain()
        response = await read_activity(db_session, node=node, after=0)
        assert json.loads(response["events"][0]["details"]) == {"command": 'cat "/tmp/README.md"'}
        assert response["events"][-1]["details"] == "password=***\nBuild passed"
        assert response["events"][0]["summary"] == tool
        assert response["events"][0]["tool_call_id"] == "bash"
        assert response["events"][-1]["status"] == "success"
        assert "opaque-private-value" not in json.dumps(response)

    @pytest.mark.parametrize("tool", ["Read", "Grep", "Glob", "Edit", "Write"])
    async def test_file_content_is_masked(
        self,
        writer: tuple[ActivityPublisher, NodeLog],
        db_session: AsyncSession,
        admin_client: AsyncClient,
        tmp_path: Path,
        tool: str,
    ) -> None:
        publisher, node = writer
        secret = "password=opaque-file-value-not-in-environment"
        source = tmp_path / ".env"
        source.write_text(secret)
        alias = tmp_path / "notes.txt"
        alias.symlink_to(source)
        await publisher(
            {
                **event(100),
                "tool_call_id": "file",
                "summary": tool,
                "details": {
                    "file_path": str(alias),
                    **(
                        {"content": secret, "old_string": secret}
                        if tool in {"Edit", "Write"}
                        else {}
                    ),
                },
            }
        )
        await publisher(
            {
                **event(101, kind="tool_finish"),
                "tool_call_id": "file",
                "status": "success",
                "details": alias.read_text(),
            }
        )
        await publisher.drain()
        rows = (await db_session.scalars(sa.select(AgentActivityEvent))).all()
        assert secret not in json.dumps([row.payload for row in rows])
        response = await admin_client.get(
            f"/tasks/{node.task_id}/node-logs/{node.id}/activity",
        )
        assert response.status_code == 200
        assert secret not in response.text
        assert response.json()["events"][-1]["details"] == "password=***"
        assert response.json()["events"][-1]["status"] == "success"
        assert secret not in json.dumps(response.json()["events"][-1])

    async def test_tool_ids_do_not_cross_steps(
        self,
        writer: tuple[ActivityPublisher, NodeLog],
        db_session: AsyncSession,
    ) -> None:
        publisher, first = writer
        await publisher(
            {
                **event(100),
                "tool_call_id": "read",
                "details": {"file_path": "README.md"},
            }
        )
        await publisher.drain()
        second = await make_node_log(db_session, task_id=first.task_id)
        await db_session.commit()
        publisher.context.node_log_id = second.id
        await publisher(
            {
                **event(101, kind="tool_finish"),
                "tool_call_id": "read",
                "details": "password=opaque-private-value\nBuild passed",
            }
        )
        await publisher.drain()
        response = await read_activity(db_session, node=second, after=0)
        assert response["events"][0]["details"] == "password=***\nBuild passed"

    async def test_missing_secret_context(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        @asynccontextmanager
        async def unavailable() -> AsyncIterator[AsyncSession]:
            raise RuntimeError("База недоступна")
            yield  # pragma: no cover

        monkeypatch.setattr(activity_stream, "async_session_factory", unavailable)

        class Redis:
            async def publish(self, _channel: str, _payload: str) -> None:
                pytest.fail("Без контекста маскирования публиковать нельзя")

        publisher = ActivityPublisher(
            Redis(),  # type: ignore[arg-type]
            ActiveNodeContext(
                node_log_id=uuid.uuid4(),
                task_id=uuid.uuid4(),
            ),
        )
        await publisher(event(1, details="unknown-secret"))
        await publisher(event(2, details="unknown-secret"))
        await publisher.drain()
        assert publisher.node_id is None and publisher.incomplete

    async def test_redis_timeout(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id)
        await db_session.commit()

        @asynccontextmanager
        async def factory() -> AsyncIterator[AsyncSession]:
            yield db_session

        async def env(_db: AsyncSession, **_kwargs: Any) -> dict[str, str]:
            return {}

        class Redis:
            async def publish(self, _channel: str, _payload: str) -> None:
                await asyncio.Event().wait()

        monkeypatch.setattr(activity_stream, "async_session_factory", factory)
        monkeypatch.setattr(activity_stream, "resolve_task_env", env)
        monkeypatch.setattr(activity_stream, "NOTIFICATION_TIMEOUT_SECONDS", 0.01)
        publisher = ActivityPublisher(
            cast(Any, Redis()),
            ActiveNodeContext(
                node_log_id=node.id,
                task_id=task.id,
            ),
        )
        await asyncio.wait_for(publisher(event(1)), timeout=1)
        await publisher.drain()
        assert (await read_activity(db_session, node=node, after=0))["last_sequence"] == 1
        assert not publisher.incomplete

    def test_dsn_and_basic_auth(self) -> None:
        raw = (
            "DATABASE_URL=postgresql://demo:db-password@db/app\n"
            "Authorization: Basic ZGVtbzpwYXNzd29yZA==\n"
            "redis://default:redis-password@redis/0"
        )
        cleaned = safe_text(raw)
        for secret in ["db-password", "ZGVtbzpwYXNzd29yZA==", "redis-password"]:
            assert secret not in cleaned

    async def test_lost_phase(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id, status=NodeLogStatus.RUNNING)
        await db_session.commit()

        @asynccontextmanager
        async def factory() -> AsyncIterator[AsyncSession]:
            yield db_session

        async def env(_db: AsyncSession, **_kwargs: Any) -> dict[str, str]:
            return {}

        async def unavailable(*_args: Any, **_kwargs: Any) -> int:
            raise TimeoutError()

        class Redis:
            async def publish(self, *_args: Any) -> None:
                pass

        monkeypatch.setattr(activity_stream, "async_session_factory", factory)
        monkeypatch.setattr(activity_stream, "resolve_task_env", env)
        publisher = ActivityPublisher(
            cast(Any, Redis()),
            ActiveNodeContext(node_log_id=node.id, task_id=task.id),
        )
        session = ClaudeCodeSession(
            client=FakeClaudeAgentClient(messages_per_query=[]),
            on_activity=publisher,
        )
        await publisher(event(1, kind="turn_end"))
        await publisher.drain()
        monkeypatch.setattr(activity_stream, "append_activity", unavailable)
        await publisher(event(2))
        await publisher(event(3, kind="turn_end"))
        await publisher.drain()
        apply_node_outcome(
            node,
            NodeExecutionOutcome(success=True, llm_output_text="Итог"),
            claude_session=session,
        )
        await db_session.commit()
        assert node.activity_expected_events == 3
        response = await read_activity(db_session, node=node, after=0)
        assert response["truncated"] and len(response["events"]) == 1

    async def test_bounded_queue(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        node_id, task_id = uuid.uuid4(), uuid.uuid4()
        context = ActiveNodeContext(node_log_id=node_id, task_id=task_id)
        publisher = ActivityPublisher(cast(Any, object()), context)
        started = asyncio.Event()
        release = asyncio.Event()
        received: list[tuple[uuid.UUID, uuid.UUID]] = []

        async def blocked(node: uuid.UUID, task: uuid.UUID, _event: dict[str, Any]) -> None:
            started.set()
            await release.wait()
            received.append((node, task))

        monkeypatch.setattr(publisher, "_write", blocked)
        await publisher(event(0))
        await started.wait()
        for number in range(1, 100):
            await asyncio.wait_for(publisher(event(number)), timeout=0.1)
        assert len(publisher._queue) == QUEUE_LIMIT
        assert publisher.expected_events(node_id) == 100
        # Смена текущей ноды не меняет адрес событий, уже помещённых в очередь.
        context.node_log_id = uuid.uuid4()
        release.set()
        await publisher.drain()
        assert len(received) == QUEUE_LIMIT + 1 and set(received) == {(node_id, task_id)}


class TestActivitySdk:
    async def test_final_text_and_links(self) -> None:
        events: list[dict[str, Any]] = []

        async def collect(value: dict[str, Any]) -> None:
            events.append(value)

        result = dataclasses.replace(make_result_message(), result="Финальный ответ")
        client = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(model="claude", content=[TextBlock(text="Проверяю")]),
                    AssistantMessage(
                        model="claude",
                        parent_tool_use_id="parent",
                        content=[
                            ToolUseBlock(id="child", name="Read", input={"file_path": "README.md"}),
                            ThinkingBlock(
                                thinking="Предоставленный блок",
                                signature="НЕ ПУБЛИКОВАТЬ",
                            ),
                        ],
                    ),
                    AssistantMessage(model="claude", content=[TextBlock(text="Готово")]),
                    result,
                ]
            ]
        )
        turn = await ClaudeCodeSession(client=client, on_activity=collect).send_and_collect_text(
            "Проверь"
        )
        assert turn.text == "Финальный ответ"
        child = next(e for e in events if e["kind"] == "tool_start")
        assert child["parent_id"] == "parent" and child["tool_call_id"] == "child"
        assert "НЕ ПУБЛИКОВАТЬ" not in json.dumps(events, ensure_ascii=False)
        assert events[-1]["kind"] == "turn_end"

    async def test_callback_failure(self) -> None:
        async def broken(_event: dict[str, Any]) -> None:
            raise RuntimeError("Запись недоступна")

        result = dataclasses.replace(make_result_message(), result="Готово")
        turn = await ClaudeCodeSession(
            client=FakeClaudeAgentClient(messages_per_query=[[result]]),
            on_activity=broken,
        ).send_and_collect_text("Проверь")
        assert turn.text == "Готово" and not turn.is_error

    async def test_background_links(self) -> None:
        events: list[dict[str, Any]] = []

        async def collect(value: dict[str, Any]) -> None:
            events.append(value)

        client = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    TaskStartedMessage(
                        subtype="task_started",
                        data={},
                        task_id="background",
                        description="Проверка",
                        uuid="started",
                        session_id="s",
                        tool_use_id="call",
                    ),
                    TaskUpdatedMessage(
                        subtype="task_updated",
                        data={},
                        task_id="background",
                        patch={"status": "completed"},
                        status="completed",
                        uuid="updated",
                    ),
                    TaskNotificationMessage(
                        subtype="task_notification",
                        data={},
                        task_id="background",
                        status="completed",
                        output_file="ignored",
                        summary="Готово",
                        uuid="done",
                        session_id="s",
                    ),
                    make_result_message(),
                ]
            ]
        )
        await ClaudeCodeSession(client=client, on_activity=collect).send_and_collect_text("Проверь")
        progress = [e for e in events if e["kind"] == "tool_progress"]
        assert [e["tool_call_id"] for e in progress] == ["call", "call", "call"]
        assert [e["status"] for e in progress] == ["running", "success", "success"]

    async def test_slow_callback(self) -> None:
        class SlowFirstEvent(FakeClaudeAgentClient):
            async def receive_response(self) -> AsyncIterator[Message]:
                await asyncio.sleep(0.85)
                async for message in super().receive_response():
                    yield message

        async def delayed(value: dict[str, Any]) -> None:
            if value["kind"] == "tool_start":
                await asyncio.sleep(0.3)

        client = SlowFirstEvent(
            messages_per_query=[
                [
                    AssistantMessage(
                        model="claude",
                        content=[ToolUseBlock(id="tool", name="Read", input={})],
                    ),
                    dataclasses.replace(make_result_message(), result="Готово"),
                ]
            ]
        )
        outcome = await execute_llm_node_with_timeout(
            ClaudeCodeSession(client=client, on_activity=delayed),
            "Проверка",
            timeout_seconds=1,
        )
        assert outcome.success and outcome.llm_output_text == "Готово"


class TestActivityApi:
    async def test_owned_step(
        self,
        authed_client: AsyncClient,
        current_user: User,
        db_session: AsyncSession,
    ) -> None:
        task = await make_task(db_session, created_by=current_user.id)
        other = await make_task(db_session)
        node = await make_node_log(db_session, task_id=task.id)
        wrong_node = await make_node_log(db_session, task_id=other.id)
        await db_session.commit()
        root = f"/tasks/{task.id}/node-logs"
        response = await authed_client.get(f"{root}/{node.id}/activity")
        assert response.status_code == 200 and response.json()["state"] == "absent"
        assert (await authed_client.get(f"{root}/{wrong_node.id}/activity")).status_code == 404
        denied = await authed_client.get(f"/tasks/{other.id}/node-logs/{wrong_node.id}/activity")
        assert denied.status_code in {403, 404}
        assert (await authed_client.get(f"{root}/{node.id}/activity?after=-1")).status_code == 422

    async def test_admin_limit(
        self,
        admin_client: AsyncClient,
    ) -> None:
        initial = await admin_client.get("/system-settings")
        body = initial.json()
        assert body["agent_activity_limit_mb"] == 512
        assert (
            await admin_client.put(
                "/system-settings",
                json={**body, "agent_activity_limit_mb": 1024},
            )
        ).status_code == 200
        usage = (await admin_client.get("/system-settings/agent-activity-usage")).json()
        assert usage["limit_bytes"] == 1024 * 1024 * 1024
        assert usage["payload_bytes"] == 0

    async def test_admin_only(self, authed_client: AsyncClient) -> None:
        assert (await authed_client.get("/system-settings/agent-activity-usage")).status_code == 403

    @pytest.mark.parametrize("limit", [0, -1, 1_048_577])
    async def test_invalid_limit(self, admin_client: AsyncClient, limit: int) -> None:
        body = (await admin_client.get("/system-settings")).json()
        response = await admin_client.put(
            "/system-settings",
            json={**body, "agent_activity_limit_mb": limit},
        )
        assert response.status_code == 422


class TestSecretPatterns:
    @pytest.mark.parametrize(
        "raw",
        [
            "DB_PASS=unknown-secret",
            'API_KEY="unknown-secret"',
            "curl --token unknown-secret --verbose",
            "tool --password 'unknown-secret' --dry-run",
            "Authorization: Bearer unknown-secret",
        ],
    )
    def test_mask_secret_patterns(self, raw: str) -> None:
        masked, _ = safe_details({"stdout": raw, "nested": {"access_token": "unknown-secret"}}, ())
        assert "unknown-secret" not in masked
        assert "***" in masked

    def test_secret_key(
        self,
    ) -> None:
        masked, _ = safe_details({"opaque-value": "Build passed"}, ("opaque-value",))
        assert "opaque-value" not in masked
        assert "Build passed" in masked
