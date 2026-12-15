"""
Индекс очереди создаётся и откатывается без изменения тестовых результатов.
"""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestQueueOrderMigration:
    async def test_round_trip(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "a24000000002")
        engine = create_async_engine(scratch_database)
        query = sa.text(
            "SELECT indexdef FROM pg_indexes WHERE tablename='test_runs' "
            "AND indexname='ix_test_runs_queue_order'"
        )
        try:
            async with engine.connect() as connection:
                assert await connection.scalar(query) is None
            run_alembic(scratch_database, "upgrade", "head")
            async with engine.connect() as connection:
                definition = await connection.scalar(query)
                assert definition and "(status, created_at, id)" in definition
            run_alembic(scratch_database, "downgrade", "a24000000002")
            async with engine.connect() as connection:
                assert await connection.scalar(query) is None
        finally:
            await engine.dispose()
