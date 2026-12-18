"""
Реальная конкуренция отдельных соединений PostgreSQL и планы новых запросов.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.base import Base
from db.models.enums import RepositoryRole
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from services.gitlab_test_contract import GitlabTestConfig
from services.gitlab_test_runs import create_gitlab_run
from services.test_profile_types import TestProfile as Profile
from services.test_run_queries import due_gitlab_runs, identical_run
from tests.factories import make_task, make_user


@pytest.fixture
async def concurrent_repository(scratch_database: str) -> AsyncIterator[Any]:
    engine = create_async_engine(scratch_database)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        user = await make_user(db)
        task = await make_task(db, created_by=user.id)
        repository = Repository(
            name="shop-service",
            git_url="https://gitlab.example/group/shop.git",
            test_profile=Profile(
                gitlab=GitlabTestConfig(project_id=33, configuration_version="v1")
            ).model_dump(),
        )
        db.add(repository)
        await db.flush()
        db.add(
            TaskRepository(
                task_id=task.id,
                repository_id=repository.id,
                role=RepositoryRole.READ_WRITE,
                branch_name="feature/test",
                base_branch="master",
            )
        )
        await db.commit()
    try:
        yield factory, task.id, repository.id
    finally:
        await engine.dispose()


class TestConcurrency:
    async def test_concurrent_deduplication(
        self,
        concurrent_repository: Any,
        gitlab_environment: Any,
    ) -> None:
        factory, task_id, repository_id = concurrent_repository

        async def create() -> uuid.UUID:
            async with factory() as db:
                task = await db.get(Task, task_id)
                assert task is not None
                run = await create_gitlab_run(
                    db=db,
                    task=task,
                    repository_id=repository_id,
                    check="unit_lint",
                    source="agent",
                    idempotency_key=uuid.uuid4(),
                )
                return run.id

        ids = await asyncio.gather(*(create() for _ in range(3)))
        assert len(set(ids)) == 1
        async with factory() as db:
            assert await db.scalar(sa.select(sa.func.count()).select_from(TestRun)) == 1
        gitlab_environment.client.start_test_pipeline.assert_not_awaited()

    async def test_dedup_and_due_query_plans(self, concurrent_repository: Any) -> None:
        factory, task_id, repository_id = concurrent_repository
        async with factory() as db:
            await db.execute(
                sa.text("""
                INSERT INTO test_runs
                  (id, task_id, repository_id, idempotency_key, identity, "check", source,
                   profile, repository_name, status, cleanup_status, provider, created_at,
                   logs, report_files, cancel_requested)
                SELECT md5('run-' || n)::uuid, :task, :repo, md5('key-' || n)::uuid,
                  md5('identity-' || n), 'unit_lint', 'agent', '{}', 'shop-service',
                  CASE WHEN n <= 10 THEN 'queued' ELSE 'passed' END, 'done',
                  CASE WHEN n <= 10 THEN 'gitlab' ELSE 'tracker' END, now(), '', '[]', false
                FROM generate_series(1, 20000) n
            """),
                {"task": task_id, "repo": repository_id},
            )
            await db.execute(sa.text("ANALYZE test_runs"))
            identity = await db.scalar(sa.text("SELECT md5('identity-100')"))
            plans = []
            assert db.bind is not None
            assert isinstance(identity, str)
            for query in [identical_run(task_id, identity), due_gitlab_runs(datetime.now(UTC))]:
                statement = str(
                    query.compile(dialect=db.bind.dialect, compile_kwargs={"literal_binds": True})
                )
                values: dict[str, Any] = {}
                plan = await db.scalar(
                    sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement), values
                )
                assert "Index" in json.dumps(plan)
                plans.append(plan)
            # Только локальная искусственная выборка; это не замер production.

            Path("/tmp/tracker-gitlab-query-plans.json").write_text(
                json.dumps(plans, indent=2, default=str)
            )
            await db.rollback()


class TestMigration:
    async def test_migration_indexes(self, db_session: Any) -> None:
        rows = (
            (
                await db_session.execute(
                    sa.text("SELECT indexname FROM pg_indexes WHERE tablename='test_runs'")
                )
            )
            .scalars()
            .all()
        )
        assert "uq_test_runs_identity" in rows
        assert "ix_test_runs_remote_due" in rows
        columns = (
            (
                await db_session.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name='test_runs'"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {"identity", "provider", "revision", "remote", "attempts"}.issubset(columns)
