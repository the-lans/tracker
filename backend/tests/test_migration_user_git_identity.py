"""Переход старой схемы на личную идентичность Git и обратная совместимость."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


async def test_existing_user_and_repeat_upgrade(scratch_database: str) -> None:
    previous, revision = "a25300000001", "fd1050000004"
    run_alembic(scratch_database, "upgrade", previous)
    engine = create_async_engine(scratch_database)
    try:
        user_id = uuid.uuid4()
        async with engine.begin() as connection:
            await connection.execute(
                sa.text(
                    "INSERT INTO users (id, email, role, is_active) "
                    "VALUES (:id, 'git@example.com', 'user', true)"
                ),
                {"id": user_id},
            )
        run_alembic(scratch_database, "upgrade", revision)
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    sa.text("SELECT email, git_user_name, git_user_email FROM users WHERE id=:id"),
                    {"id": user_id},
                )
            ).one()
            assert tuple(row) == ("git@example.com", None, None)
        run_alembic(scratch_database, "downgrade", previous)
        run_alembic(scratch_database, "upgrade", revision)
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    sa.text("SELECT email, git_user_name, git_user_email FROM users WHERE id=:id"),
                    {"id": user_id},
                )
            ).one()
            assert tuple(row) == ("git@example.com", None, None)
    finally:
        await engine.dispose()
