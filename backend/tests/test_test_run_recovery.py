"""
Повтор временного сбоя не скрывает баги тестов и не меняет снимок кода.
"""

from __future__ import annotations

import asyncio
import errno
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task
from services import test_admission, test_runs
from services.test_run_metrics import TestRunMonitor
from services.test_run_recovery import transient_infrastructure_error
from tasks import test_runs as test_jobs
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_test_runs import configured_task as configured_task


class TestRunRecovery:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Эти сценарии проверяют итог/диагностику, допуск проверяется отдельно.
        monkeypatch.setattr(
            test_admission,
            "acquire",
            AsyncMock(
                return_value=(
                    {"slot": 0, "memory": 768 * 1024 * 1024, "stage": "run"},
                    None,
                )
            ),
        )

    @pytest.mark.parametrize(
        ("error", "code", "transient"),
        [
            (OSError(errno.ECONNRESET, "Соединение потеряно"), None, True),
            (OSError(errno.ENOSPC, "Нет места"), None, False),
            (OSError(errno.EACCES, "Нет прав"), None, False),
            (RuntimeError("Cannot connect to the Docker daemon"), 125, True),
            (RuntimeError("Cannot connect to the Docker daemon"), 1, False),
            (RuntimeError("unauthorized"), 125, False),
            (RuntimeError("image not found"), 125, False),
            (RuntimeError("pytest: not found"), 127, False),
        ],
    )
    def test_only_confirmed_transport_failures_are_transient(
        self, error: BaseException, code: int | None, transient: bool
    ) -> None:
        assert transient_infrastructure_error(error, exit_code=code) is transient

    @pytest.mark.parametrize(
        ("failure", "expected", "calls"),
        [
            (OSError(errno.ECONNRESET, "Соединение потеряно"), "passed", 2),
            (OSError(errno.ECONNRESET, "Соединение потеряно"), "ci_error", 2),
            (test_runs.ComposeFailed(1, "assert False"), "failed", 1),
            (test_runs.ComposeFailed(127, "pytest: not found"), "ci_error", 1),
            (TimeoutError(), "timed_out", 1),
        ],
    )
    async def test_retry_history(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        failure: BaseException,
        expected: str,
        calls: int,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        monkeypatch.setattr(test_runs, "INFRA_RETRY_DELAY_SECONDS", 0)
        monkeypatch.setattr(test_runs, "prepare", AsyncMock())
        monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value="[]"))
        count = 0

        async def command(*args: Any, **kwargs: Any) -> str:
            nonlocal count
            count += 1
            if count == 1 or (expected == "ci_error" and calls == 2):
                raise failure
            return "1 passed"

        async def cleanup(*args: Any, **kwargs: Any) -> None:
            await test_runs.update_run(run.id, cleanup_status="done")

        monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)
        monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
        await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert run.status == expected and count == calls
        history = run.profile.get("infrastructure_attempts", [])
        assert len(history) == (1 if calls == 2 else 0)
        if history:
            assert history[0]["reason"] == "infrastructure_unavailable"
            assert "Соединение потеряно" in history[0]["error"]
            assert "Повтор 1" in run.logs

    async def test_retry_budget_and_cleanup_gate(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        run.status = "ci_error"
        run.termination_reason = "infrastructure_unavailable"
        run.error = "Соединение потеряно"
        run.cleanup_status = "failed"
        await db_session.commit()
        assert not await test_runs.schedule_infrastructure_retry(run.id)
        run.cleanup_status = "done"
        run.cancel_requested = True
        await db_session.commit()
        assert not await test_runs.schedule_infrastructure_retry(run.id)
        run.cancel_requested = False
        await db_session.commit()
        assert await test_runs.schedule_infrastructure_retry(run.id)
        await db_session.refresh(run)
        assert run.status == "retrying" and len(run.profile["infrastructure_attempts"]) == 1
        run.status = "ci_error"
        run.termination_reason = "infrastructure_unavailable"
        await db_session.commit()
        assert not await test_runs.schedule_infrastructure_retry(run.id)

    def test_checkpoint_restore(self, tmp_path: Path) -> None:
        source = tmp_path / "repo"
        (source / ".git").mkdir(parents=True)
        (source / "code.py").write_text("original")
        directory = tmp_path / "run"
        directory.mkdir()
        test_runs.prepare_check_snapshot(source, directory)
        (source / "code.py").write_text("new live change")
        (directory / "source" / "code.py").write_text("test mutation")
        (directory / "source" / "generated.txt").write_text("temporary")
        test_runs.prepare_check_snapshot(source, directory)
        assert (directory / "source" / "code.py").read_text() == "original"
        assert not (directory / "source" / "generated.txt").exists()

    async def test_worker_loss_retry(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        run.status = "ci_error"
        run.termination_reason = "worker_lost"
        run.error = "Воркер прогона потерял связь"
        await db_session.commit()
        (tmp_path / "checkpoint").mkdir()
        (tmp_path / "checkpoint.ready").touch()
        (tmp_path / "source").mkdir()
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
        queued = Mock()
        monkeypatch.setattr("tasks.test_runs.execute_test_run.apply_async", queued)
        await test_runs.cleanup_run(run.id)
        await db_session.refresh(run)
        assert run.status == "retrying" and run.cleanup_status == "done"
        assert (tmp_path / "checkpoint").is_dir() and not (tmp_path / "source").exists()
        queued.assert_called_once()

    async def test_retry_redelivery(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        run.status = "retrying"
        run.next_attempt_at = datetime.now(UTC) - timedelta(seconds=10)
        run.heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
        run.profile = {**run.profile, "infrastructure_attempts": [{"attempt": 1}]}
        await db_session.commit()
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
        queued: list[str] = []
        monkeypatch.setattr("tasks.test_runs.execute_test_run.delay", queued.append)
        await test_runs.recover_runs()
        assert queued == [str(run.id)]
        await db_session.refresh(run)
        assert len(run.profile["infrastructure_attempts"]) == 1

    @pytest.mark.parametrize("reason", ["oom_killed", "timeout", "executor_error", "report_error"])
    async def test_permanent_failure_never_schedules_retry(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        reason: str,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        run.status = "ci_error"
        run.termination_reason = reason
        run.cleanup_status = "done"
        await db_session.commit()
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        assert not await test_runs.schedule_infrastructure_retry(run.id)
        await db_session.refresh(run)
        assert not run.profile.get("infrastructure_attempts")

    async def test_waits_for_retry_owner(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        count = 0

        async def attempt(run_id: uuid.UUID) -> bool:
            nonlocal count
            count += 1
            await test_runs.update_run(run_id, status="running" if count == 1 else "passed")
            return count == 1

        monkeypatch.setattr(test_runs, "_execute_attempt", attempt)
        await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert count == 2 and run.status == "passed"

    async def test_recovers_pending_retry(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        run.status = "ci_error"
        run.termination_reason = "infrastructure_unavailable"
        run.cleanup_status = "done"
        run.profile = {**run.profile, "infrastructure_retry_pending": True}
        await db_session.commit()
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
        enqueue = Mock()
        monkeypatch.setattr("tasks.test_runs.execute_test_run.apply_async", enqueue)
        await test_runs.recover_runs()
        await db_session.refresh(run)
        assert run.status == "retrying" and not run.profile["infrastructure_retry_pending"]
        assert len(run.profile["infrastructure_attempts"]) == 1
        enqueue.assert_called_once()

    async def test_live_owner_blocks_recovery(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        docker = AsyncMock(return_value="")
        monkeypatch.setattr(test_runs, "docker_command", docker)
        monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
        enqueue = Mock()
        monkeypatch.setattr("tasks.test_runs.cleanup_test_run.delay", enqueue)
        started, release = asyncio.Event(), asyncio.Event()
        prepare_calls = 0

        async def prepare(_executor: Any) -> None:
            nonlocal prepare_calls
            prepare_calls += 1
            started.set()
            await release.wait()

        async def cleanup(*_args: Any, **_kwargs: Any) -> None:
            await test_runs.update_run(run.id, cleanup_status="done")

        async def sample(_monitor: Any) -> None:
            await asyncio.Event().wait()

        async def finish(monitor: Any, **_kwargs: Any) -> Any:
            return monitor.snapshot

        monkeypatch.setattr(test_runs, "prepare", prepare)
        real_cleanup = test_runs.cleanup_run
        monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
        monkeypatch.setattr(test_runs.ComposeExecutor, "command", AsyncMock(return_value="passed"))
        monkeypatch.setattr(TestRunMonitor, "sample", sample)
        monkeypatch.setattr(TestRunMonitor, "finish", finish)
        old = asyncio.create_task(test_runs._execute_attempt(run.id))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await test_runs.update_run(
                run.id, heartbeat_at=datetime.now(UTC) - timedelta(minutes=5)
            )
            await test_runs.recover_runs()
            await db_session.refresh(run)
            assert run.status == "preparing"
            assert not await test_runs.schedule_infrastructure_retry(run.id)
            assert not await test_runs._execute_attempt(run.id)
            await real_cleanup(run.id)
            enqueue.assert_not_called()
            release.set()
            await asyncio.wait_for(old, 3)
            await db_session.refresh(run)
            assert run.status == "passed" and prepare_calls == 1
            assert not run.profile.get("infrastructure_attempts")
            assert all(call.args[0] != "rm" for call in docker.await_args_list)
        finally:
            release.set()
            if not old.done():
                old.cancel()
            await asyncio.gather(old, return_exceptions=True)


async def test_resource_wait_never_publishes_false_terminal_result(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from db.models.test_runs import TestRun
    from tasks.test_runs import execute_test_run

    task, repository = configured_task
    run = await test_runs.create_run(
        db=db_session,
        task=task,
        repository_id=repository.id,
        check="unit",
        source="manual",
        idempotency_key=uuid.uuid4(),
    )
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
    monkeypatch.setattr(
        test_admission,
        "acquire",
        AsyncMock(return_value=({"slot": 0, "memory": 2048 * 1024**2}, None)),
    )
    monkeypatch.setattr(
        test_runs, "prepare", AsyncMock(side_effect=test_admission.ResourceWait("Ожидание памяти"))
    )
    monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
    monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
    dispatch = Mock()
    monkeypatch.setattr(execute_test_run, "apply_async", dispatch)
    original_update = test_runs.update_run
    statuses = []

    async def update(run_id: uuid.UUID, **values: Any) -> None:
        if "heartbeat_at" in values and "status" not in values:
            return
        if "status" in values:
            statuses.append(values["status"])
        await original_update(run_id, **values)

    async def cleanup(run_id: uuid.UUID, **kwargs: Any) -> None:
        current = await db_session.get(TestRun, run_id)
        assert current is not None
        await original_update(
            run_id,
            cleanup_status="done",
            profile={**current.profile, "test_environment_cleaned": True},
        )

    monkeypatch.setattr(test_runs, "update_run", update)
    monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
    monkeypatch.setattr(
        test_jobs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    monkeypatch.setattr(test_admission, "queue_predecessor", AsyncMock(return_value=None))
    await test_jobs._execute(run.id)
    await db_session.refresh(run)
    assert run.status == "queued"
    assert "ci_error" not in statuses and "failed" not in statuses
    dispatch.assert_called_once()


async def test_successful_build_cleanup_error_has_infrastructure_diagnosis(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from services import test_build_cache

    task, repository = configured_task
    run = await test_runs.create_run(
        db=db_session,
        task=task,
        repository_id=repository.id,
        check="unit",
        source="manual",
        idempotency_key=uuid.uuid4(),
    )
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    monkeypatch.setattr(test_admission, "acquire", AsyncMock(return_value=({"slot": 0}, None)))
    monkeypatch.setattr(test_admission, "build_limit", AsyncMock(return_value=1536 * 1024**2))
    monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
    monkeypatch.setattr(test_build_cache, "resolve_repos_root", lambda: tmp_path)
    commands = AsyncMock(return_value="")
    monkeypatch.setattr(test_runs.ComposeExecutor, "command", commands)
    monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        test_runs, "docker_command", AsyncMock(side_effect=RuntimeError("cleanup unavailable"))
    )
    # Метрики не обращаются к БД конкурентно с основной проверкой.
    original_update = test_runs.update_run

    async def update(run_id: uuid.UUID, **values: Any) -> None:
        if "heartbeat_at" not in values:
            await original_update(run_id, **values)

    async def prepare(executor: test_runs.ComposeExecutor) -> None:
        (tmp_path / "compose.json").write_text('{"services":{}}')
        await test_runs.build_test_images(executor)

    async def cleanup(*args: Any, **kwargs: Any) -> None:
        await original_update(run.id, cleanup_status="done")

    monkeypatch.setattr(test_runs, "update_run", update)
    monkeypatch.setattr(test_runs, "prepare", prepare)
    monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
    await test_runs.execute_run(run.id)
    await db_session.refresh(run)
    assert commands.await_count == 2  # create + build успешны, тесты не запускались
    assert run.status == "ci_error" and run.termination_reason == "builder_cleanup_error"
    assert run.resource_usage
    diagnosis = run.resource_usage["diagnosis"]
    assert diagnosis["phase"] == "builder_cleanup"
    assert diagnosis["category"] == "infrastructure"
    assert "Сборка завершена" in diagnosis["reason"]
    assert run.error and "cleanup unavailable" in run.error
