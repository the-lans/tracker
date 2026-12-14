"""
Добавляющая миграция результата сохраняет данные и совместима со старой схемой.
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.models.repositories import Repository
from db.models.test_runs import TestRun as Run
from tests.factories import make_task
from tests.migration_support import run_alembic


class TestResultMigration:
    async def test_old_columns_and_data_survive(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "head")
        engine = create_async_engine(scratch_database)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                task = await make_task(db)
                repository = Repository(
                    name="migration-check", git_url="https://example.com/check.git"
                )
                db.add(repository)
                await db.flush()
                run = Run(
                    task_id=task.id,
                    repository_id=repository.id,
                    idempotency_key=uuid.uuid4(),
                    repository_name=repository.name,
                    check="unit",
                    source="manual",
                    profile={},
                    status="passed",
                    exit_code=0,
                    report_files=[],
                    logs="preserve",
                )
                db.add(run)
                await db.commit()
                identity = run.id
            run_alembic(scratch_database, "downgrade", "a24000000001")
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        sa.text("SELECT status, exit_code, logs FROM test_runs WHERE id=:id"),
                        {"id": identity},
                    )
                ).one()
                assert tuple(row) == ("passed", 0, "preserve")
            run_alembic(scratch_database, "upgrade", "head")
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        sa.text(
                            "SELECT status, execution_result IS NULL FROM test_runs WHERE id=:id"
                        ),
                        {"id": identity},
                    )
                ).one()
                assert tuple(row) == ("passed", True)
        finally:
            await engine.dispose()
