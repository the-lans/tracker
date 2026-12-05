"""
Миграция политики очистки сохраняет существующие расписания.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestDockerImageMigration:
    async def test_existing_schedule_and_round_trip(self, scratch_database: str) -> None:
        previous = "d4a06fd8e70b"
        revision = "e5b17ae9f81c"
        run_alembic(scratch_database, "upgrade", previous)
        engine = create_async_engine(scratch_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text(
                        "INSERT INTO periodic_tasks "
                        "(id, name, display_name, description, task_path, "
                        "schedule_type, interval_seconds, is_enabled) VALUES "
                        "(:id, 'demo', 'Демо', '', 'tasks.demo', 'interval', 123, false)"
                    ),
                    {"id": uuid.uuid4()},
                )
            for _ in range(2):
                run_alembic(scratch_database, "upgrade", revision)
                async with engine.connect() as connection:
                    row = (
                        await connection.execute(
                            sa.text(
                                "SELECT interval_seconds, is_enabled, "
                                "image_retention_days, last_result "
                                "FROM periodic_tasks WHERE name='demo'"
                            )
                        )
                    ).one()
                    assert tuple(row) == (123, False, 7, None)
                    assert await connection.scalar(
                        sa.text("SELECT to_regclass('docker_image_states')")
                    )
                run_alembic(scratch_database, "downgrade", previous)
        finally:
            await engine.dispose()
