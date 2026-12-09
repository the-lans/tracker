"""Дополнительные сообщения не меняют существующую историю при миграции."""

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestMigrationChatFollowups:
    async def test_chat_followups_migration_roundtrip(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "abc120608003")
        engine = create_async_engine(scratch_database)
        user_id, chat_id = uuid.uuid4(), uuid.uuid4()
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO users (id,email,role,is_active) "
                        "VALUES (:id,'followup@example.com','user',true)"
                    ),
                    {"id": user_id},
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO chats (id,user_id,title,draft) "
                        "VALUES (:id,:user,'Чат','Сохранённый текст')"
                    ),
                    {"id": chat_id, "user": user_id},
                )
            for _ in range(2):
                run_alembic(scratch_database, "upgrade", "acc120609004")
                async with engine.connect() as conn:
                    assert (
                        await conn.scalar(sa.text("SELECT draft FROM chats")) == "Сохранённый текст"
                    )
                    assert (
                        await conn.scalar(sa.text("SELECT generation_draft_snapshot FROM chats"))
                        is None
                    )
                    await conn.execute(
                        sa.text(
                            "SELECT parent_generation_id,local_input_encrypted FROM chat_messages"
                        )
                    )
                run_alembic(scratch_database, "downgrade", "abc120608003")
        finally:
            await engine.dispose()
