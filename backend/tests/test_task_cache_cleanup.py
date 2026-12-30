"""
Уборка воспроизводимых данных не затрагивает работу и повторно открытые задачи.
"""

import asyncio
import json
import subprocess
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import ParentSummaryStatus, TaskStatus
from db.models.repositories import Repository
from db.models.tasks import Task, TaskParentSummary
from db.models.test_runs import TestRun
from services import task_cache_cleanup as service
from services.task_cache_cleanup import (
    CacheCleanupResult,
    clean_rebuildable,
    cleanup_finished_task_cache,
    pending_cache_cleanup,
)
from services.task_status import _finish_values
from tests.factories import make_task, make_user

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


def project(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    (repo / ".gitignore").write_text(".pytest_cache/\n.venv/\n")
    cache = repo / ".pytest_cache"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").write_text(TAG)
    (cache / "nodeids").write_text("[]")
    (repo / "source.py").write_text("unique")
    return repo


class TestWorkspaceCleanup:
    @pytest.mark.parametrize("tracked", [False, True])
    def test_known_cache_and_tracked_files(self, tmp_path: Path, tracked: bool) -> None:
        repo = project(tmp_path)
        if tracked:
            subprocess.run(
                ["git", "-C", str(repo), "add", "-f", ".pytest_cache/nodeids"],
                capture_output=True,
                check=True,
            )
        result = clean_rebuildable(tmp_path)
        assert result["complete"]
        assert (repo / ".pytest_cache").exists() is tracked
        assert (repo / "source.py").read_text() == "unique"
        assert (repo / ".git").is_dir()

    def test_unknown_data(self, tmp_path: Path) -> None:
        repo = project(tmp_path)
        dependency = repo / ".venv"
        dependency.mkdir()
        (dependency / "my-work.txt").write_text("unpublished")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "important.txt").write_text("keep")
        (repo / ".mypy_cache").symlink_to(outside, target_is_directory=True)
        clean_rebuildable(tmp_path)
        assert (dependency / "my-work.txt").read_text() == "unpublished"
        assert (outside / "important.txt").read_text() == "keep"

    @pytest.mark.parametrize(
        "fields",
        [
            {"status": TaskStatus.IN_PROGRESS},
            {"chat_active": True},
            {"occupies_slot": True},
            {"finished_at": NOW + timedelta(hours=1)},
        ],
    )
    async def test_busy_or_reopened(
        self, db_session: AsyncSession, tmp_path: Path, fields: dict[str, Any]
    ) -> None:
        values: dict[str, Any] = {"status": TaskStatus.DONE, "finished_at": NOW, **fields}
        task = await make_task(db_session, **values)
        repo = project(tmp_path / task.code)
        await cleanup_finished_task_cache(
            db_session, task_id=task.id, finished_at=NOW, repos_root=tmp_path
        )
        assert (repo / ".pytest_cache").is_dir()
        assert task.workspace_cache_cleaned_at is None

    async def test_idempotency(self, db_session: AsyncSession, tmp_path: Path) -> None:
        task = await make_task(db_session, status=TaskStatus.DONE, finished_at=NOW)
        repo = project(tmp_path / task.code)
        first = await cleanup_finished_task_cache(
            db_session, task_id=task.id, finished_at=NOW, repos_root=tmp_path
        )
        assert first["removed"] == ["repo/.pytest_cache"]
        assert task.workspace_cache_cleaned_at is not None
        assert (repo / "source.py").exists()
        assert (
            await cleanup_finished_task_cache(
                db_session, task_id=task.id, finished_at=NOW, repos_root=tmp_path
            )
        )["skipped"]
        assert _finish_values(TaskStatus.DONE, TaskStatus.NEW)["workspace_cache_cleaned_at"] is None

    async def test_cancelled_cleanup(
        self, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = await make_task(db_session, status=TaskStatus.DONE, finished_at=NOW)
        started, release = threading.Event(), threading.Event()

        def work(path: Path, *, after: str | None = None) -> CacheCleanupResult:
            started.set()
            release.wait(5)
            return {"complete": True, "removed": []}

        monkeypatch.setattr("services.task_cache_cleanup.clean_rebuildable", work)
        operation = asyncio.create_task(
            cleanup_finished_task_cache(
                db_session, task_id=task.id, finished_at=NOW, repos_root=tmp_path
            )
        )
        await asyncio.to_thread(started.wait, 5)
        operation.cancel()
        await asyncio.sleep(0.01)
        assert not operation.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await operation

    async def test_pending_scan_uses_partial_index(
        self, db_session: AsyncSession, tmp_path: Path
    ) -> None:

        author = await make_user(db_session)
        rows = [
            {
                "id": uuid.uuid4(),
                "code": f"RR-{900000 + n}",
                "title": "fixture",
                "description": "",
                "created_by": author.id,
                "status": TaskStatus.DONE,
                "finished_at": NOW,
                "workspace_cache_cleaned_at": NOW if n >= 10 else None,
            }
            for n in range(5000)
        ]
        await db_session.execute(sa.insert(Task), rows)

        repo = Repository(name="perf-cache", git_url="https://git.example.com/repo.git")
        db_session.add(repo)
        await db_session.flush()
        await db_session.execute(
            sa.insert(TestRun),
            [
                {
                    "task_id": rows[n]["id"],
                    "repository_id": repo.id,
                    "idempotency_key": uuid.uuid4(),
                    "check": "unit",
                    "source": "manual",
                    "profile": {},
                    "repository_name": repo.name,
                    "status": "running" if n == 0 else "passed",
                    "cleanup_status": "done",
                }
                for n in range(1000)
            ],
        )
        await db_session.execute(sa.text("ANALYZE tasks"))
        await db_session.execute(sa.text("ANALYZE test_runs"))
        query = pending_cache_cleanup()
        sql = str(
            query.compile(
                dialect=db_session.get_bind().dialect, compile_kwargs={"literal_binds": True}
            )
        )
        plan = (
            await db_session.execute(sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql))
        ).scalar_one()
        if isinstance(plan, str):
            plan = json.loads(plan)
        assert "ix_tasks_pending_workspace_cache_cleanup" in json.dumps(plan)
        assert len((await db_session.execute(query)).all()) == 9
        Path("/tmp/tracker-workspace-cache-query-plan.json").write_text(json.dumps(plan, indent=2))

    @pytest.mark.parametrize("limit", ["entries", "time"])
    def test_resume(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:

        repo = project(tmp_path)
        for number in range(12):
            (repo / f"aaa-{number:02}").write_text("keep")
        nested = repo / "zzz" / "nested"
        nested.mkdir(parents=True)
        cache = nested / ".pytest_cache"
        cache.mkdir()
        (cache / "CACHEDIR.TAG").write_text(TAG)
        monkeypatch.setattr(service, "MAX_SCAN_ENTRIES", 3)
        if limit == "time":
            ticks = iter(range(0, 10000, 30))
            monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        cursor = None
        for number in range(30):
            result = clean_rebuildable(tmp_path, after=cursor)
            if result["complete"]:
                break
            next_cursor = result["cursor"]
            assert next_cursor is not None
            assert cursor is None or Path(next_cursor).parts > Path(cursor).parts
            cursor = next_cursor
        else:
            pytest.fail("Обход не продвигается")
        assert number > 0
        assert not cache.exists()
        assert len(list(repo.glob("aaa-*"))) == 12
        assert (repo / "source.py").read_text() == "unique"

    async def test_queue_progress(
        self, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        tasks = [
            await make_task(db_session, status=TaskStatus.DONE, finished_at=NOW) for _ in range(21)
        ]
        first_batch = (await db_session.execute(service.pending_cache_cleanup())).all()
        assert len(first_batch) == 20
        unvisited = {task.id for task in tasks} - {row.id for row in first_batch}
        received: list[str | None] = []

        def partial(path: Path, *, after: str | None = None) -> CacheCleanupResult:
            received.append(after)
            return {"complete": False, "removed": [], "cursor": "repo/aaa"}

        monkeypatch.setattr(service, "clean_rebuildable", partial)
        for identifier, finished in first_batch:
            assert finished is not None
            await cleanup_finished_task_cache(
                db_session, task_id=identifier, finished_at=finished, repos_root=tmp_path
            )
        second_batch = (await db_session.execute(service.pending_cache_cleanup())).all()
        assert second_batch[0].id in unvisited
        identifier, finished = first_batch[0]
        assert finished is not None
        await cleanup_finished_task_cache(
            db_session, task_id=identifier, finished_at=finished, repos_root=tmp_path
        )
        assert received[-1] == "repo/aaa"
        task = await db_session.get(Task, identifier)
        assert task is not None and task.workspace_cache_cleaned_at is None
        reset = _finish_values(TaskStatus.DONE, TaskStatus.NEW)
        assert reset["workspace_cache_cleanup_cursor"] is None
        assert reset["workspace_cache_cleanup_attempted_at"] is None

    async def test_failed_cleanup(
        self, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        first = await make_task(
            db_session,
            status=TaskStatus.DONE,
            finished_at=NOW,
            workspace_cache_cleanup_cursor="repo/previous",
        )
        second = await make_task(
            db_session, status=TaskStatus.DONE, finished_at=NOW + timedelta(seconds=1)
        )

        def fail(path: Path, *, after: str | None = None) -> CacheCleanupResult:
            raise OSError("fixture")

        monkeypatch.setattr(service, "clean_rebuildable", fail)
        with pytest.raises(OSError, match="fixture"):
            await cleanup_finished_task_cache(
                db_session, task_id=first.id, finished_at=NOW, repos_root=tmp_path
            )
        rows = (await db_session.execute(service.pending_cache_cleanup())).all()
        assert rows[0].id == second.id
        assert first.workspace_cache_cleaned_at is None
        assert first.workspace_cache_cleanup_cursor == "repo/previous"
        assert first.workspace_cache_cleanup_attempted_at is not None

    @pytest.mark.parametrize(
        ("child_status", "summary_status", "blocked"),
        [
            (TaskStatus.IN_PROGRESS, ParentSummaryStatus.PENDING, True),
            (TaskStatus.PAUSED, ParentSummaryStatus.PENDING, False),
            (TaskStatus.IN_PROGRESS, ParentSummaryStatus.READY, False),
        ],
    )
    async def test_summary_guard(
        self,
        db_session: AsyncSession,
        child_status: TaskStatus,
        summary_status: ParentSummaryStatus,
        blocked: bool,
    ) -> None:
        parent = await make_task(db_session, status=TaskStatus.DONE, finished_at=NOW)
        other = await make_task(db_session, status=TaskStatus.DONE, finished_at=NOW)
        child = await make_task(db_session, status=child_status)
        db_session.add(
            TaskParentSummary(
                parent_task_id=parent.id,
                child_task_id=child.id,
                status=summary_status,
            )
        )
        await db_session.commit()
        rows = (await db_session.execute(pending_cache_cleanup())).all()
        identifiers = {row.id for row in rows}
        assert (parent.id not in identifiers) is blocked
        assert other.id in identifiers
