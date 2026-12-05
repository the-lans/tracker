"""
Привязка бота сохраняет фактического адресата старого отправителя.
"""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


@pytest.fixture
def migration_scripts() -> ScriptDirectory:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    return ScriptDirectory.from_config(config)


class TestBindingMigration:
    def test_single_head(self, migration_scripts: ScriptDirectory) -> None:
        assert len(migration_scripts.get_heads()) == 1

    @pytest.mark.parametrize(
        "previous",
        [
            ("base",),
            ("fa1050000001",),
            ("e5b17ae9f81c",),
            ("fb1050000002",),
            ("fb1050000002", "e5b17ae9f81c"),
        ],
        ids=["empty", "telegram", "cleanup", "binding", "both"],
    )
    async def test_upgrade_from_each_branch(
        self, scratch_database: str, previous: tuple[str, ...], migration_scripts: ScriptDirectory
    ) -> None:
        for revision in previous:
            run_alembic(scratch_database, "upgrade", revision)
        run_alembic(scratch_database, "upgrade", "head")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                    == migration_scripts.get_current_head()
                )
                assert await connection.scalar(sa.text("SELECT to_regclass('docker_image_states')"))
                row = (
                    await connection.execute(
                        sa.text(
                            "SELECT deploy_telegram_channel, deploy_telegram_bot_username, "
                            "deploy_telegram_binding FROM system_settings"
                        )
                    )
                ).one()
                assert row == (None, None, None)
        finally:
            await engine.dispose()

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
