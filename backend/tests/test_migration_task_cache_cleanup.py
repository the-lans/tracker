"""
Миграция маркера/индекса и обратный переход на прежнюю схему.
"""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestCacheCleanupMigration:
    async def test_roundtrip(self, scratch_database: str) -> None:
        previous, current = "fd1050000005", "fd1050000006"
        run_alembic(scratch_database, "upgrade", previous)
        engine = create_async_engine(scratch_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("UPDATE system_settings SET test_logs_retention_hours=72")
                )
            for _ in range(2):
                run_alembic(scratch_database, "upgrade", current)
                async with engine.connect() as connection:
                    assert (
                        await connection.scalar(
                            sa.text(
                                "SELECT count(*) FROM information_schema.columns "
                                "WHERE table_name='tasks' "
                                "AND column_name IN ('workspace_cache_cleaned_at', "
                                "'workspace_cache_cleanup_attempted_at', "
                                "'workspace_cache_cleanup_cursor') AND is_nullable='YES'"
                            )
                        )
                        == 3
                    )
                    assert (
                        await connection.scalar(
                            sa.text(
                                "SELECT count(*) FROM pg_indexes "
                                "WHERE indexname='ix_tasks_pending_workspace_cache_cleanup'"
                            )
                        )
                        == 1
                    )
                    assert (
                        await connection.scalar(
                            sa.text("SELECT test_logs_retention_hours FROM system_settings")
                        )
                        == 72
                    )
                run_alembic(scratch_database, "downgrade", previous)
        finally:
            await engine.dispose()
