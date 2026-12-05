"""
Привязка бота сохраняет фактического адресата старого отправителя.
"""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestBindingMigration:
    async def test_upgrade_and_downgrade(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "fa1050000001")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("UPDATE system_settings SET deploy_telegram_channel = '42'")
                )
            run_alembic(scratch_database, "upgrade", "fb1050000002")
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        sa.text(
                            "SELECT deploy_telegram_channel, deploy_telegram_bot_username, "
                            "deploy_telegram_binding FROM system_settings"
                        )
                    )
                ).one()
                assert row == ("42", None, None)
            run_alembic(scratch_database, "downgrade", "fa1050000001")
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        sa.text("SELECT deploy_telegram_channel FROM system_settings")
                    )
                    == "42"
                )
        finally:
            await engine.dispose()
