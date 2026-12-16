"""
Настройки диска мигрируют с сохранением прежних значений и откатом.
"""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestDiskMigration:
    async def test_upgrade_and_downgrade(self, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "a24000000003")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("UPDATE system_settings SET test_memory_budget_mb=4096 WHERE id=1")
                )
            run_alembic(scratch_database, "upgrade", "a25000000001")
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        sa.text(
                            "SELECT test_memory_budget_mb, disk_warning_gib, disk_critical_gib, "
                            "disk_build_reserve_gib, task_session_retention_days, "
                            "chat_history_retention_days FROM system_settings"
                        )
                    )
                ).one()
                assert tuple(row) == (4096, 10, 5, 3, 180, 180)
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text(
                        "INSERT INTO periodic_tasks (id, name, display_name, description, "
                        "task_path, schedule_type, "
                        "interval_seconds, is_enabled) VALUES (gen_random_uuid(), "
                        "'monitor_disk_space', "
                        "'Disk', 'Disk monitor', 'tasks.periodic.monitor_disk_space', "
                        "'interval', 300, true)"
                    )
                )
            run_alembic(scratch_database, "downgrade", "a24000000003")
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        sa.text(
                            "SELECT count(*) FROM periodic_tasks WHERE name='monitor_disk_space'"
                        )
                    )
                    == 0
                )
            run_alembic(scratch_database, "upgrade", "a25000000001")
        finally:
            await engine.dispose()
