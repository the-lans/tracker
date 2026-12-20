"""
Обратимая миграция измерений на чистой временной базе.
"""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestTokenUsageMigration:
    async def test_token_usage_upgrade_and_downgrade(self, *, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "a25200000001")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.connect() as connection:
                nullable = (
                    (
                        await connection.execute(
                            sa.text(
                                "SELECT is_nullable FROM information_schema.columns "
                                "WHERE column_name='token_usage' "
                                "AND table_name IN ('node_logs','chat_messages')"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert nullable == ["YES", "YES"]
            run_alembic(scratch_database, "downgrade", "a25100000001")
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(sa.text("SELECT to_regclass('token_usage_events')"))
                    is None
                )
            run_alembic(scratch_database, "upgrade", "a25200000001")
        finally:
            await engine.dispose()
