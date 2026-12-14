"""
Деплой ждёт работу, но сохраняет задачи в восстановимом ожидании.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import (
    ManualRequestStatus,
    ManualRequestType,
    NodeLogStatus,
    NodeType,
    TaskStatus,
)
from db.models.pipelines import Node
from db.models.prompts import TaskManualRequestQueue
from db.models.tasks import Task
from db.models.test_runs import TestRun as CheckRun
from services.maintenance import MAINTENANCE_KEY, RECOVERY_KEY, mark_session_recovered
from tasks import session_worker
from tests.factories import make_node_log, make_repository, make_task, make_user
from tests.test_plan_mode import _non_closing_session_factory

_spec = importlib.util.spec_from_file_location(
    "deploy_sessions",
    Path(__file__).resolve().parents[2] / "scripts/deploy_sessions.py",
)
assert _spec is not None and _spec.loader is not None
_deploy = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _deploy
_spec.loader.exec_module(_deploy)


class TestDeploymentState:
    @pytest.mark.parametrize(
        ("status", "blockers", "waiting"),
        [
            (TaskStatus.IN_PROGRESS, 1, 0),
            (TaskStatus.PAUSED, 0, 1),
            (TaskStatus.PLAN_REVIEW, 1, 0),
            (TaskStatus.AWAITING_INPUT, 1, 0),
            (TaskStatus.REBASE_CONFLICT, 1, 0),
            (TaskStatus.DONE, 0, 0),
        ],
    )
    async def test_task_state(
        self, db_session: AsyncSession, status: TaskStatus, blockers: int, waiting: int
    ) -> None:
        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=status)
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == blockers
        assert state.waiting == ([task.id] if waiting else [])

    @pytest.mark.parametrize("answered", [False, True])
    async def test_saved_question(self, db_session: AsyncSession, answered: bool) -> None:
        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=TaskStatus.AWAITING_INPUT)
        node = Node(
            name="Вопрос",
            node_type=NodeType.PLAIN_PROMPT,
            created_by=owner.id,
            task_id=task.id,
            order_index=0,
            is_library_item=False,
        )
        db_session.add(node)
        await db_session.flush()
        log = await make_node_log(
            db_session, task_id=task.id, node_id=node.id, status=NodeLogStatus.AWAITING_DECISION
        )
        log.decision_checkpoint = {"questionnaire": {"questions": []}}
        log.user_input_text = "Ответ" if answered else None
        await db_session.flush()
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == 0
        assert state.waiting == [task.id]

    async def test_paused_with_active_node_blocks(self, db_session: AsyncSession) -> None:
        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=TaskStatus.PAUSED)
        node = Node(
            name="Работа",
            node_type=NodeType.PLAIN_PROMPT,
            created_by=owner.id,
            task_id=task.id,
            order_index=0,
            is_library_item=False,
        )
        db_session.add(node)
        await db_session.flush()
        await make_node_log(
            db_session, task_id=task.id, node_id=node.id, status=NodeLogStatus.RUNNING
        )
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == 1
        assert not state.waiting

    async def test_paused_with_manual_request_blocks(self, db_session: AsyncSession) -> None:

        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=TaskStatus.PAUSED)
        db_session.add(
            TaskManualRequestQueue(
                task_id=task.id,
                requested_by=owner.id,
                request_type=ManualRequestType.FREEFORM_PROMPT,
                raw_prompt_text="Работа",
                status=ManualRequestStatus.PROCESSING,
            )
        )
        await db_session.flush()
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == 1
        assert not state.waiting

    async def test_paused_with_task_chat_blocks(self, db_session: AsyncSession) -> None:
        owner = await make_user(db_session)
        await make_task(db_session, created_by=owner.id, status=TaskStatus.PAUSED, chat_active=True)
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == 1
        assert not state.waiting

    async def test_saved_plan_is_recoverable(self, db_session: AsyncSession) -> None:
        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=TaskStatus.PLAN_REVIEW)
        node = Node(
            name="План",
            node_type=NodeType.PLAN_PROMPT,
            created_by=owner.id,
            task_id=task.id,
            order_index=0,
            is_library_item=False,
        )
        db_session.add(node)
        await db_session.flush()
        log = await make_node_log(
            db_session, task_id=task.id, node_id=node.id, status=NodeLogStatus.AWAITING_DECISION
        )
        log.pending_plan_text = "Сохранённый план"
        await db_session.flush()
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == 0
        assert state.waiting == [task.id]

    async def test_legacy_worker_blocks_pause(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner = await make_user(db_session)
        await make_task(db_session, created_by=owner.id, status=TaskStatus.PAUSED)
        monkeypatch.delattr(_deploy.maintenance, "admission_lock")
        state = await _deploy.deployment_state(db_session)
        assert state.blockers == 1
        assert not state.waiting


class TestDeploymentWithChecks:
    @pytest.fixture
    async def check(self, db_session: AsyncSession) -> tuple[Task, CheckRun]:
        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=TaskStatus.PAUSED)
        repository = await make_repository(db_session)
        run = CheckRun(
            task_id=task.id,
            repository_id=repository.id,
            repository_name=repository.name,
            idempotency_key=uuid.uuid4(),
            check="unit",
            source="manual",
            profile={},
            status="queued",
            cleanup_status="pending",
            report_files=[],
            logs="",
        )
        db_session.add(run)
        await db_session.flush()
        return task, run

    @pytest.mark.parametrize(
        "status", ["queued", "awaiting_limit", "agent", "preparing", "running", "retrying"]
    )
    @pytest.mark.parametrize("action", ["count", "stop"])
    async def test_checks_do_not_block(
        self,
        *,
        db_session: AsyncSession,
        check: tuple[Task, CheckRun],
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        status: str,
        action: str,
    ) -> None:
        task, run = check
        run.status = status
        await db_session.flush()
        await redis_client.set(MAINTENANCE_KEY, "1", ex=60)
        monkeypatch.setattr(
            _deploy, "async_session_factory", _non_closing_session_factory(db_session)
        )
        docker, stop = AsyncMock(), AsyncMock()
        monkeypatch.setattr(_deploy, "run_docker", docker)
        monkeypatch.setattr(_deploy, "stop_task_session_containers", stop)
        await _deploy.main(action, ["old-session-worker"])
        if action == "count":
            assert capsys.readouterr().out.strip() == "0"
            docker.assert_not_awaited()
            stop.assert_not_awaited()
        else:
            docker.assert_awaited_once_with(
                "stop", "--time", "10", "old-session-worker", check=True
            )
            stop.assert_awaited_once_with(task.id)
        await db_session.refresh(run)
        assert run.status == status and run.cleanup_status == "pending"
        assert run.cancel_requested is False


class TestSessionRecovery:
    @pytest.mark.parametrize("action", ["stop", "recover"])
    async def test_preserves_waiting_task(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        action: str,
        redis_client: Redis,
    ) -> None:

        owner = await make_user(db_session)
        task = await make_task(db_session, created_by=owner.id, status=TaskStatus.PAUSED)

        monkeypatch.setattr(
            _deploy, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(
            _deploy, "maintenance_active", AsyncMock(return_value=action != "recover")
        )
        stop = AsyncMock()
        schedule = Mock(
            side_effect=lambda key: asyncio.create_task(
                mark_session_recovered(redis_client, task.id)
            )
        )
        monkeypatch.setattr(_deploy, "RECOVERY_POLL_SECONDS", 0.001)
        if action == "recover":
            await redis_client.hset(
                RECOVERY_KEY, mapping={"_manifest": "1", str(task.id): "pending"}
            )
        docker = AsyncMock()
        monkeypatch.setattr(_deploy, "run_docker", docker)
        monkeypatch.setattr(_deploy, "stop_task_session_containers", stop)
        monkeypatch.setattr(session_worker.restore_paused_task, "delay", schedule)
        await _deploy.main(action, ["old-session-worker"])
        if action == "stop":
            docker.assert_awaited_once_with(
                "stop", "--time", "10", "old-session-worker", check=True
            )
            stop.assert_awaited_once_with(task.id)
            schedule.assert_not_called()
        else:
            schedule.assert_called_once_with(str(task.id))
            stop.assert_not_called()
        await db_session.refresh(task)
        assert task.status == TaskStatus.PAUSED

    async def test_timeout(self, redis_client: Redis, monkeypatch: pytest.MonkeyPatch) -> None:

        key = str(uuid.uuid4())
        await redis_client.hset(RECOVERY_KEY, mapping={"_manifest": "1", key: "pending"})
        monkeypatch.setattr(_deploy, "RECOVERY_TIMEOUT_SECONDS", 0)
        monkeypatch.setattr(session_worker.restore_paused_task, "delay", Mock())
        with pytest.raises(RuntimeError, match="Не восстановлены сессии"):
            await _deploy.recover_sessions(redis_client)
        assert await redis_client.hget(RECOVERY_KEY, key) == b"pending"

    async def test_missing_manifest(self, redis_client: Redis) -> None:
        with pytest.raises(RuntimeError, match="Потерян список"):
            await _deploy.recover_sessions(redis_client)

    async def test_busy_task_is_not_stopped(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        owner = await make_user(db_session)
        await make_task(db_session, created_by=owner.id, status=TaskStatus.IN_PROGRESS)
        await redis_client.set(MAINTENANCE_KEY, "1", ex=60)

        monkeypatch.setattr(
            _deploy, "async_session_factory", _non_closing_session_factory(db_session)
        )
        docker = AsyncMock()
        monkeypatch.setattr(_deploy, "run_docker", docker)
        with pytest.raises(RuntimeError, match="заблокировано"):
            await _deploy.main("stop", ["worker"])
        docker.assert_not_called()
