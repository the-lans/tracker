"""
Настройки Telegram добавляются с безопасными значениями по умолчанию.
"""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestMigration:
    async def test_upgrade_and_downgrade(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "d4a06fd8e70b")
        run_alembic(scratch_database, "upgrade", "fa1050000001")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        sa.text(
                            "SELECT deploy_telegram_enabled, deploy_telegram_waiting_enabled, "
                            "deploy_telegram_token_encrypted, deploy_telegram_templates "
                            "FROM system_settings"
                        )
                    )
                ).one()
                assert row == (False, True, None, None)
            run_alembic(scratch_database, "downgrade", "d4a06fd8e70b")
            async with engine.connect() as connection:
                columns = (
                    await connection.execute(
                        sa.text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'system_settings' "
                            "AND column_name LIKE 'deploy_telegram_%'"
                        )
                    )
                ).all()
                assert columns == []
        finally:
            await engine.dispose()
