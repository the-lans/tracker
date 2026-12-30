"""Существующие настройки получают 48 часов, миграция обратима и не удаляет логи."""

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


async def test_defaults_constraint_and_roundtrip(scratch_database: str) -> None:
    previous, revision = "fd1050000004", "fd1050000005"
    run_alembic(scratch_database, "upgrade", previous)
    engine = create_async_engine(scratch_database)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("UPDATE system_settings SET app_logs_retention_days=17 WHERE id=1")
            )
        run_alembic(scratch_database, "upgrade", revision)
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    sa.text("SELECT app_logs_retention_days FROM system_settings WHERE id=1")
                )
                == 17
            )
            assert (
                await connection.scalar(
                    sa.text("SELECT test_logs_retention_hours FROM system_settings WHERE id=1")
                )
                == 48
            )
            assert (
                await connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM information_schema.columns WHERE "
                        "table_name='test_runs' AND column_name='logs_cleaned_at'"
                    )
                )
                == 1
            )
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("UPDATE system_settings SET test_logs_retention_hours=0 WHERE id=1")
            )
        with pytest.raises(sa.exc.IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("UPDATE system_settings SET test_logs_retention_hours=-1 WHERE id=1")
                )
        run_alembic(scratch_database, "downgrade", previous)
        run_alembic(scratch_database, "upgrade", revision)
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    sa.text("SELECT test_logs_retention_hours FROM system_settings WHERE id=1")
                )
                == 48
            )
    finally:
        await engine.dispose()
