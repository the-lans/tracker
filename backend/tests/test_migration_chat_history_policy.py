"""Миграция чатов продолжает общую базу main, сохраняя её настройки."""

import subprocess
import uuid
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.deploy_support import load_script
from tests.migration_support import run_alembic


class TestChatHistoryMigration:
    async def test_upgrade_and_round_trip(self, scratch_database: str) -> None:
        parents = {"f106a71c9201"}
        for parent in sorted(parents):
            run_alembic(scratch_database, "upgrade", parent)
        engine = create_async_engine(scratch_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text(
                        "UPDATE system_settings SET deploy_telegram_enabled=true, "
                        "deploy_telegram_channel='@release-channel' WHERE id=1"
                    )
                )
                await connection.execute(
                    sa.text(
                        "INSERT INTO periodic_tasks "
                        "(id, name, display_name, description, task_path, schedule_type, "
                        "interval_seconds, is_enabled, image_retention_days) "
                        "VALUES (:id, 'chat-rebase-guard', 'Демо', '', 'tasks.demo', "
                        "'interval', 123, false, 11)"
                    ),
                    {"id": uuid.uuid4()},
                )
            for _ in range(2):
                run_alembic(scratch_database, "upgrade", "head")
                async with engine.connect() as connection:
                    settings = (
                        await connection.execute(
                            sa.text(
                                "SELECT chat_direct_history_days, deploy_telegram_enabled, "
                                "deploy_telegram_channel FROM system_settings WHERE id=1"
                            )
                        )
                    ).one()
                    assert tuple(settings) == (15, True, "@release-channel")
                    assert await connection.scalar(
                        sa.text("SELECT to_regclass('docker_image_states')")
                    )
                    assert (
                        await connection.scalar(
                            sa.text(
                                "SELECT image_retention_days FROM periodic_tasks "
                                "WHERE name='chat-rebase-guard'"
                            )
                        )
                        == 11
                    )
                run_alembic(scratch_database, "downgrade", "f106a71c9201")
                async with engine.connect() as connection:
                    versions = await connection.scalars(
                        sa.text("SELECT version_num FROM alembic_version")
                    )
                    assert set(versions) == parents
                    assert (
                        await connection.scalar(
                            sa.text(
                                "SELECT deploy_telegram_channel FROM system_settings WHERE id=1"
                            )
                        )
                        == "@release-channel"
                    )
        finally:
            await engine.dispose()

    def test_code_rollback_preserves_revision(self, tmp_path: Path) -> None:
        module = load_script("rollback_migrations")
        directory = tmp_path / "alembic/versions"
        directory.mkdir(parents=True)
        for parent in ("f106a71c9201",):
            (directory / f"{parent}.py").write_text(f"revision={parent!r}\ndown_revision=None\n")
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "База",
            ],
            check=True,
        )
        source = (
            Path(__file__).resolve().parents[2]
            / "alembic/versions/e5b170e9f81c_chat_history_policy.py"
        )
        target = directory / source.name
        target.write_bytes(source.read_bytes())
        assert module.compatible_files(tmp_path, "HEAD", ["e5b170e9f81c"]) == [target]
