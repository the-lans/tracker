"""
Сохранение результата, дедлайны и восстановление без повторения команды.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task
from db.models.test_runs import TestRun as Run
from services import test_admission, test_preflight, test_runs, test_service_pool
from services.errors import ValidationError
from services.task_artifacts import task_artifacts_dir
from services.test_profile_types import TestProfile as Profile
from services.test_run_metrics import TestRunMonitor as Monitor
from services.test_run_results import ExecutionResult
from services.test_runs import save_reports as real_save_reports
from tasks import test_runs as test_jobs
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_test_runs import configured_task as configured_task


@pytest.fixture
async def finalization_case(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> SimpleNamespace:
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
        AsyncMock(return_value=({"slot": 0, "memory": 268435456}, None)),
    )
    monkeypatch.setattr(test_runs, "prepare", AsyncMock())
    command = AsyncMock(return_value="")
    monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)

    async def sample(self: Monitor) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(Monitor, "sample", sample)
    monkeypatch.setattr(Monitor, "_sample", AsyncMock())
    monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))

    async def cleanup(run_id: uuid.UUID, **kwargs: object) -> None:
        await test_runs.update_run(run_id, cleanup_status="done")
        await db_session.refresh(run)
        await test_runs._complete_execution_result(run)

    monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
    deliveries = []
    monkeypatch.setattr(
        test_jobs.cleanup_test_run, "apply_async", lambda **kw: deliveries.append(kw)
    )
    return SimpleNamespace(run=run, command=command, deliveries=deliveries)


class TestResultCheckpoint:
    async def test_result_precedes_reports(
        self,
        finalization_case: SimpleNamespace,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ready, release = asyncio.Event(), asyncio.Event()

        async def reports(*args: object, **kwargs: object) -> list[str]:
            ready.set()
            await release.wait()
            return []

        monkeypatch.setattr(test_runs, "save_reports", reports)
        work = asyncio.create_task(test_runs.execute_run(finalization_case.run.id))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            await db_session.refresh(finalization_case.run)
            result = ExecutionResult.model_validate(finalization_case.run.execution_result)
            assert result.status == "passed" and result.phase == "reports"
            assert finalization_case.run.finished_at is None
            await test_runs.execute_run(finalization_case.run.id)
            finalization_case.command.assert_awaited_once()
        finally:
            release.set()
            await asyncio.wait_for(work, 3)
        await db_session.refresh(finalization_case.run)
        assert finalization_case.run.status == "passed"
        assert finalization_case.run.execution_result["phase"] == "done"

    @pytest.mark.parametrize("phase", ["reports", "cleanup"])
    async def test_timeout_recovery(
        self,
        finalization_case: SimpleNamespace,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        phase: str,
    ) -> None:
        async def reports(*args: object, **kwargs: object) -> list[str]:
            await asyncio.Event().wait()
            return []

        method = "save_reports" if phase == "reports" else "cleanup_run"
        original = getattr(test_runs, method)
        monkeypatch.setattr(test_runs, method, reports)
        monkeypatch.setattr(test_runs, "_finalization_seconds", lambda _: 0.3)
        await asyncio.wait_for(test_runs.execute_run(finalization_case.run.id), 3)
        await db_session.refresh(finalization_case.run)
        assert finalization_case.run.termination_reason == "finalization_timeout"
        assert finalization_case.run.execution_result["status"] == "passed"
        assert finalization_case.run.execution_result["phase"] == phase
        assert finalization_case.run.cleanup_status == "failed"
        assert len(finalization_case.deliveries) == 1
        monkeypatch.setattr(test_runs, method, original)
        monkeypatch.setattr(test_runs, "_finalization_seconds", lambda _: 3)
        await test_runs.execute_run(finalization_case.run.id)
        await db_session.refresh(finalization_case.run)
        assert finalization_case.run.status == "passed"
        finalization_case.command.assert_awaited_once()

    async def test_fresh_heartbeat_does_not_hide_result(
        self, finalization_case: SimpleNamespace, db_session: AsyncSession
    ) -> None:
        run = finalization_case.run
        run.status = "running"
        run.started_at = datetime.now(UTC)
        run.heartbeat_at = datetime.now(UTC)
        result = ExecutionResult(
            attempt_started_at=run.started_at,
            completed_at=datetime.now(UTC),
            status="passed",
            exit_code=0,
            command_started=True,
            phase="reports",
        )
        run.execution_result = result.model_dump(mode="json")
        await db_session.commit()
        await test_runs.recover_lost_run(run.id, datetime.now(UTC) - timedelta(seconds=120))
        await db_session.refresh(run)
        assert run.status == "passed" and run.execution_result["phase"] == "done"
        finalization_case.command.assert_not_awaited()

    async def test_unknown_exit_code(
        self, finalization_case: SimpleNamespace, db_session: AsyncSession
    ) -> None:
        finalization_case.command.side_effect = test_runs.ComposeFailed(3, "unknown code")
        await test_runs.execute_run(finalization_case.run.id)
        await db_session.refresh(finalization_case.run)
        run = finalization_case.run
        assert run.status == "check_error" and run.exit_code == 3
        assert run.execution_result["status"] == "check_error"
        assert run.execution_result["phase"] == "done" and run.cleanup_status == "done"
        assert run.finished_at is not None
        finalization_case.command.assert_awaited_once()

    async def test_resume_duration(
        self, finalization_case: SimpleNamespace, db_session: AsyncSession
    ) -> None:
        run = finalization_case.run
        run.status = "running"
        run.started_at = datetime.now(UTC) - timedelta(seconds=1200)
        run.resource_usage = {
            "phase": "tests",
            "phases": [
                {
                    "phase": "tests",
                    "started_at": run.started_at.isoformat(),
                    "duration_seconds": 1200,
                }
            ],
        }
        run.execution_result = ExecutionResult(
            attempt_started_at=run.started_at,
            completed_at=datetime.now(UTC),
            status="passed",
            exit_code=0,
            command_started=True,
        ).model_dump(mode="json")
        await db_session.commit()
        await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert run.status == "passed" and run.execution_result["phase"] == "done"
        assert run.resource_usage["phases"][-1]["duration_seconds"] >= 1200
        finalization_case.command.assert_not_awaited()

    async def test_missing_reports_on_resume(
        self,
        finalization_case: SimpleNamespace,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run = finalization_case.run
        run.status = "running"
        run.started_at = datetime.now(UTC)
        run.profile = {**run.profile, "report_paths": ["report.xml"]}
        run.execution_result = ExecutionResult(
            attempt_started_at=run.started_at,
            completed_at=datetime.now(UTC),
            status="passed",
            exit_code=0,
            command_started=True,
            phase="reports",
        ).model_dump(mode="json")
        await db_session.commit()
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path / "removed")
        monkeypatch.setattr(test_runs, "save_reports", real_save_reports)
        monkeypatch.setattr(
            test_runs,
            "docker_command",
            AsyncMock(side_effect=RuntimeError("No such object: removed")),
        )
        await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert run.status == "ci_error" and run.termination_reason == "report_error"
        assert run.resource_usage["report_diagnostics"]
        assert run.execution_result["status"] == "passed"
        assert run.execution_result["finalization_error"]
        assert len(finalization_case.deliveries) == 1
        finalization_case.command.assert_not_awaited()

    async def test_old_attempt_cannot_write(
        self, finalization_case: SimpleNamespace, db_session: AsyncSession
    ) -> None:
        run = finalization_case.run
        run.started_at = datetime.now(UTC)
        run.status = "running"
        await db_session.commit()
        result = ExecutionResult(
            attempt_started_at=run.started_at - timedelta(seconds=1),
            completed_at=datetime.now(UTC),
            status="passed",
            exit_code=0,
            command_started=True,
        )
        with pytest.raises(test_runs.AttemptSuperseded):
            await test_runs._store_execution_result(run, result, initial=True)
        await db_session.refresh(run)
        assert run.execution_result is None

    async def test_persistence_failure_releases_owner(
        self,
        finalization_case: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            test_runs, "save_reports", AsyncMock(side_effect=OSError("report failed"))
        )
        monkeypatch.setattr(
            test_runs, "_fail_finalization", AsyncMock(side_effect=OSError("database down"))
        )
        with pytest.raises(OSError):
            await asyncio.wait_for(test_runs.execute_run(finalization_case.run.id), 3)
        monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
        await test_runs.execute_run(finalization_case.run.id)
        finalization_case.command.assert_awaited_once()


class TestFinalizationCompletion:
    @pytest.mark.parametrize("phase", ["diagnostics", "reports"])
    @pytest.mark.parametrize("available", [False, True])
    async def test_reports_before_cleanup(
        self,
        *,
        finalization_case: SimpleNamespace,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        phase: Literal["diagnostics", "reports"],
        available: bool,
    ) -> None:
        run = finalization_case.run
        task = await db_session.get(Task, run.task_id)
        assert task is not None
        directory = tmp_path / "run"
        source = directory / "source"
        source.mkdir(parents=True)
        if available:
            (source / "report.xml").write_text("preserve-report")
        run.status = "ci_error"
        run.started_at = datetime.now(UTC)
        run.termination_reason = "finalization_timeout"
        run.cleanup_error = "Служебное завершение не закончено. Повторите очистку."
        run.error = "Превышен общий бюджет завершения"
        run.profile = {**run.profile, "report_paths": ["report.xml"]}
        run.execution_result = ExecutionResult(
            attempt_started_at=run.started_at,
            completed_at=datetime.now(UTC),
            status="passed",
            exit_code=0,
            command_started=True,
            phase=phase,
            finalization_error=run.error,
        ).model_dump(mode="json")
        await db_session.commit()

        async def docker(*args: str) -> str:
            if args[0] == "inspect":
                raise RuntimeError("No such object: removed container")
            return ""

        monkeypatch.setattr(test_runs, "run_directory", lambda *_: directory)
        monkeypatch.setattr(test_runs, "save_reports", real_save_reports)
        monkeypatch.setattr(test_runs, "docker_command", docker)
        monkeypatch.setattr(test_service_pool, "cleanup", AsyncMock())
        monkeypatch.setattr(test_admission, "mark_cleanup", AsyncMock())
        monkeypatch.setattr(test_admission, "release", AsyncMock())
        await test_runs._cleanup_run(run.id, include_agent=False, reschedule_retries=False)
        await db_session.refresh(run)
        assert run.status == ("passed" if available else "ci_error")
        assert run.cleanup_status == "done" and run.execution_result["phase"] == "done"
        assert not directory.exists()
        if available:
            assert len(run.report_files) == 1
            assert (
                task_artifacts_dir(task.code) / run.report_files[0]
            ).read_text() == "preserve-report"
        else:
            assert run.report_files == []
            assert run.resource_usage["report_diagnostics"]
            assert run.execution_result["finalization_error"]
        finalization_case.command.assert_not_awaited()

    @pytest.mark.parametrize("oom", [False, True])
    async def test_recovery_preserves_oom(
        self, finalization_case: SimpleNamespace, db_session: AsyncSession, oom: bool
    ) -> None:
        run = finalization_case.run
        run.started_at = datetime.now(UTC)
        run.status = "ci_error"
        run.termination_reason = "report_error"
        run.resource_usage = {
            "containers": [
                {
                    "id": "test",
                    "name": "test",
                    "service": "app",
                    "measured_at": datetime.now(UTC).isoformat(),
                    "status": "exited",
                    "oom_killed": oom,
                }
            ]
        }
        run.execution_result = ExecutionResult(
            attempt_started_at=run.started_at,
            completed_at=datetime.now(UTC),
            status="failed",
            exit_code=1,
            command_started=True,
            phase="cleanup",
            finalization_error="report failed",
        ).model_dump(mode="json")
        await db_session.commit()
        await test_runs._complete_execution_result(run)
        await db_session.refresh(run)
        assert run.status == ("ci_error" if oom else "failed")
        assert run.termination_reason == ("oom_killed" if oom else None)
        assert run.execution_result["phase"] == "done"
        assert run.execution_result["finalization_error"] is None


class TestPreflight:
    def test_required_names_only(self) -> None:
        profile = Profile(required_environment=["TOKEN", "EMPTY"])
        with pytest.raises(ValidationError) as error:
            test_preflight.validate_environment(profile, {"EMPTY": " ", "SECRET": "do-not-leak"})
        assert "TOKEN" in str(error.value) and "EMPTY" in str(error.value)
        assert "do-not-leak" not in str(error.value)

    @pytest.mark.parametrize("kind", ["space", "inodes", "okay"])
    def test_storage(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
        stats = SimpleNamespace(
            f_bavail=0 if kind == "space" else 1000,
            f_frsize=4096,
            f_files=1000,
            f_favail=0 if kind == "inodes" else 1000,
        )
        monkeypatch.setattr(os, "statvfs", lambda _: stats)
        if kind == "okay":
            test_preflight.validate_storage(tmp_path, Profile())
        else:
            with pytest.raises(ValidationError):
                test_preflight.validate_storage(tmp_path, Profile())

    async def test_default_does_not_poll_docker(self) -> None:
        docker = AsyncMock()
        await test_preflight.validate_docker_storage(docker, Profile())
        docker.assert_not_awaited()

    async def test_docker_host_storage(self) -> None:
        docker = AsyncMock(
            side_effect=[
                '"/var/lib/docker"',
                "disk 1000 100 900 10% /storage\ndisk 1000 100 900 10% /storage",
            ]
        )
        await test_preflight.validate_docker_storage(docker, Profile(min_free_inodes=10))
        assert docker.await_count == 2
        assert docker.await_args is not None
        assert "type=bind,src=/var/lib/docker,dst=/storage,readonly" in docker.await_args.args


class TestAtomicReport:
    async def test_local_copy_is_published(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "run"
        source = root / "source"
        source.mkdir(parents=True)
        (source / "report.xml").write_text("complete")
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "artifacts"))
        run = Run(id=uuid.uuid4(), profile={"report_paths": ["report.xml"]})
        task = Task(code="RR-ATOMIC")
        paths = await test_runs.save_reports(run, task, root)
        assert len(paths) == 1
        destination = tmp_path / "artifacts" / task.code / paths[0]
        assert destination.read_text() == "complete"
        assert not list(destination.parent.glob(".tracker-upload-report-*"))
