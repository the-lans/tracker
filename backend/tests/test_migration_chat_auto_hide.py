"""Миграция сохраняет пользователей и поддерживает повторное применение."""

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestMigrationChatAutoHide:
    async def test_auto_hide_migration_roundtrip(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "a9c120608001")
        engine = create_async_engine(scratch_database)
        user_id = uuid.uuid4()
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text(
                        "INSERT INTO users (id, email, role, is_active) "
                        "VALUES (:id, :email, 'user', true)"
                    ),
                    {"id": user_id, "email": "migration-auto-hide@example.com"},
                )
            for _ in range(2):
                run_alembic(scratch_database, "upgrade", "aac120608002")
                async with engine.connect() as connection:
                    assert (
                        await connection.scalar(sa.text("SELECT chat_auto_hide_days FROM users"))
                        == 14
                    )
                run_alembic(scratch_database, "downgrade", "a9c120608001")
                async with engine.connect() as connection:
                    assert await connection.scalar(sa.text("SELECT id FROM users")) == user_id
        finally:
            await engine.dispose()
