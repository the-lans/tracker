"""
Срок от завершения задачи, сохранение итогов и безопасная повторная очистка.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from db.models.enums import PeriodicRunStatus, PeriodicScheduleType, TaskStatus
from db.models.periodic import PeriodicTask
from db.models.repositories import Repository
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services.ci_log_files import log_relative, open_log
from services.system_settings import get_system_settings
from services.test_attempts import restart_attempt
from services.test_log_retention import CLEANUP_BATCH_SIZE, purge_old_test_logs
from tasks import periodic
from tests.factories import make_task
from tests.migration_support import run_alembic

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


async def make_run(db: AsyncSession, **task_fields: Any) -> tuple[Task, TestRun]:
    fields: dict[str, Any] = dict(status=TaskStatus.DONE, finished_at=NOW - timedelta(hours=49))
    fields.update(task_fields)
    task = await make_task(db, **fields)
    repo = Repository(name="retention-test", git_url="https://example.com/repo.git")
    db.add(repo)
    await db.flush()
    run = TestRun(
        task_id=task.id,
        repository_id=repo.id,
        idempotency_key=uuid.uuid4(),
        check="unit",
        source="manual",
        profile={},
        repository_name=repo.name,
        status="passed",
        cleanup_status="done",
        logs="old logs",
        summary="Итог",
        exit_code=0,
        finished_at=NOW - timedelta(hours=49),
    )
    db.add(run)
    await db.commit()
    return task, run


class TestLogRetention:
    @pytest.mark.parametrize("status", [TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.ARCHIVED])
    async def test_cleans_only_logs_and_is_idempotent(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        status: TaskStatus,
    ) -> None:
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
        task, run = await make_run(db_session, status=status)
        (tmp_path / task.code).mkdir()
        report = tmp_path / task.code / "report.xml"
        report.write_text("keep report")
        run.attempts = [{"status": "failed", "log_artifact": log_relative(run.id)}]
        run.log_artifact = log_relative(run.id, 2)
        run.report_files = ["report.xml"]
        for number in (1, 2):
            with open_log(task.code, run.id, write=True, attempt=number) as file:
                file.write(b"full log")
        await db_session.commit()
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 1
        await db_session.refresh(run)
        assert run.logs == ""
        assert run.logs_cleaned_at == NOW
        assert run.log_artifact is None
        assert run.attempts == [{"status": "failed", "log_artifact": None}]
        assert (run.status, run.exit_code, run.summary) == ("passed", 0, "Итог")
        assert report.read_text() == "keep report"
        assert not list((tmp_path / task.code / "test-logs").iterdir())
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 0
        restart_attempt(run)
        assert run.logs_cleaned_at is None

    @pytest.mark.parametrize("age", [timedelta(hours=47), timedelta(hours=48)])
    async def test_boundary_and_recent_tasks(
        self, db_session: AsyncSession, age: timedelta
    ) -> None:
        _, run = await make_run(db_session, finished_at=NOW - age)
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 0
        assert run.logs == "old logs"

    @pytest.mark.parametrize(
        "fields",
        [
            {"status": TaskStatus.IN_PROGRESS},
            {"status": TaskStatus.NEW},
            {"chat_active": True},
            {"occupies_slot": True},
            {"finished_at": None},
        ],
    )
    async def test_busy_or_reopened_task_is_protected(
        self, db_session: AsyncSession, fields: dict[str, object]
    ) -> None:
        _, run = await make_run(db_session, **fields)
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 0
        assert run.logs == "old logs"

    @pytest.mark.parametrize(
        "status,cleanup,age",
        [
            ("running", "done", 49),
            ("retrying", "done", 49),
            ("passed", "pending", 49),
            ("passed", "done", 1),
        ],
    )
    async def test_active_cleanup_and_new_run_are_protected(
        self, db_session: AsyncSession, status: str, cleanup: str, age: int
    ) -> None:
        _, run = await make_run(db_session)
        run.status = status
        run.cleanup_status = cleanup
        run.finished_at = NOW - timedelta(hours=age)
        await db_session.commit()
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 0
        assert run.logs == "old logs"

    async def test_custom_term_and_forever(self, db_session: AsyncSession) -> None:
        _, run = await make_run(db_session)
        assert await purge_old_test_logs(db_session, now=NOW, hours=0) == 0
        assert await purge_old_test_logs(db_session, now=NOW, hours=72) == 0
        assert await purge_old_test_logs(db_session, now=NOW, hours=24) == 1
        assert run.logs == ""

    async def test_failed_file_cleanup_keeps_database_for_retry(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, run = await make_run(db_session)

        def fail(*args: object, **kwargs: object) -> None:
            raise PermissionError("test")

        monkeypatch.setattr("services.test_log_retention.remove_log", fail)
        with pytest.raises(PermissionError):
            await purge_old_test_logs(db_session, now=NOW, hours=48)
        await db_session.rollback()
        await db_session.refresh(run)
        assert run.logs == "old logs"
        assert run.logs_cleaned_at is None

    async def test_bounded_batch(self, db_session: AsyncSession) -> None:
        _, run = await make_run(db_session)
        for _ in range(CLEANUP_BATCH_SIZE):
            db_session.add(
                TestRun(
                    task_id=run.task_id,
                    repository_id=run.repository_id,
                    idempotency_key=uuid.uuid4(),
                    check="unit",
                    source="manual",
                    profile={},
                    repository_name="test",
                    status="passed",
                    cleanup_status="done",
                    logs="log",
                    finished_at=NOW - timedelta(hours=49),
                )
            )
        await db_session.commit()
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == CLEANUP_BATCH_SIZE
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 1

    async def test_other_active_run_protects_task(self, db_session: AsyncSession) -> None:
        _, run = await make_run(db_session)
        db_session.add(
            TestRun(
                task_id=run.task_id,
                repository_id=run.repository_id,
                idempotency_key=uuid.uuid4(),
                check="lint",
                source="manual",
                profile={},
                repository_name="test",
                status="running",
                cleanup_status="pending",
                logs="active",
            )
        )
        await db_session.commit()
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 0
        assert run.logs == "old logs"

    async def test_periodic_task_uses_saved_setting(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, run = await make_run(db_session)
        settings = await get_system_settings(db_session)
        settings.test_logs_retention_hours = 72
        await db_session.commit()
        captured = []
        monkeypatch.setattr(
            periodic, "_run_periodic", lambda name, body: captured.append((name, body))
        )
        periodic.purge_old_test_logs.run()
        assert captured[0][0] == "purge_old_test_logs"
        # Дата берётся воркером; для проверки границы используем его текущее время.
        task = await db_session.get(Task, run.task_id)
        assert task is not None
        task.finished_at = datetime.now(UTC) - timedelta(hours=49)
        run.finished_at = task.finished_at
        await db_session.commit()
        await captured[0][1](db_session)
        assert run.logs == "old logs"
        settings.test_logs_retention_hours = 24
        await db_session.commit()
        await captured[0][1](db_session)
        assert run.logs == ""

    async def test_periodic_run_records_success(
        self, scratch_database: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run_alembic(scratch_database, "upgrade", "head")
        engine = create_async_engine(scratch_database)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(periodic, "async_session_factory", factory)
        captured = []
        monkeypatch.setattr(
            periodic, "_run_periodic", lambda name, body: captured.append((name, body))
        )
        try:
            async with factory() as db:
                task, run = await make_run(db)
                task.finished_at = datetime.now(UTC) - timedelta(hours=49)
                run.finished_at = task.finished_at
                run_id = run.id
                db.add(
                    PeriodicTask(
                        name="purge_old_test_logs",
                        display_name="Очистка логов проверок",
                        description="test",
                        task_path="tasks.periodic.purge_old_test_logs",
                        schedule_type=PeriodicScheduleType.INTERVAL,
                        interval_seconds=3600,
                        is_enabled=True,
                    )
                )
                await db.commit()
            periodic.purge_old_test_logs.run()
            await periodic._run_periodic_async(*captured[0])
            async with factory() as db:
                restored_run = await db.get(TestRun, run_id)
                assert restored_run is not None
                assert restored_run.logs == "" and restored_run.logs_cleaned_at is not None
                assert (
                    await db.scalar(
                        sa.select(PeriodicTask.last_run_status).where(
                            PeriodicTask.name == "purge_old_test_logs"
                        )
                    )
                    is PeriodicRunStatus.SUCCESS
                )
        finally:
            await engine.dispose()

    async def test_symlink_directory_cannot_delete_external_files(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "uploads"))
        task, run = await make_run(db_session)
        task_dir = tmp_path / "uploads" / task.code
        task_dir.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        protected = outside / f"{run.id}.log"
        protected.write_text("keep")
        (task_dir / "test-logs").symlink_to(outside, target_is_directory=True)
        with pytest.raises(OSError):
            await purge_old_test_logs(db_session, now=NOW, hours=48)
        await db_session.rollback()
        await db_session.refresh(run)
        assert protected.read_text() == "keep"
        assert run.logs_cleaned_at is None
        assert run.logs == "old logs"

    async def test_missing_artifact_directory_is_not_recreated(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        uploads = tmp_path / "uploads"
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(uploads))
        _, run = await make_run(db_session)
        assert await purge_old_test_logs(db_session, now=NOW, hours=48) == 1
        assert run.logs == ""
        assert not uploads.exists()
