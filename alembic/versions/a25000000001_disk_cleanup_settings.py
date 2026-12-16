"""
Настройки контроля диска и сроков хранения сессий.
"""

import os

import sqlalchemy as sa
from alembic import op

revision = "a25000000001"
down_revision = "a24000000003"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column("disk_build_reserve_gib", sa.Integer(), nullable=False, server_default="3"),
    )
    op.create_check_constraint(
        "ck_disk_build_reserve_gib", "system_settings", "disk_build_reserve_gib BETWEEN 1 AND 1024"
    )
    op.add_column(
        "system_settings",
        sa.Column("disk_warning_gib", sa.Integer(), nullable=False, server_default="10"),
    )
    op.create_check_constraint(
        "ck_disk_warning_gib", "system_settings", "disk_warning_gib BETWEEN 1 AND 1024"
    )
    op.add_column(
        "system_settings",
        sa.Column("disk_critical_gib", sa.Integer(), nullable=False, server_default="5"),
    )
    op.create_check_constraint(
        "ck_disk_critical_gib",
        "system_settings",
        "disk_critical_gib BETWEEN 1 AND 1024",
    )
    op.add_column(
        "system_settings",
        sa.Column("disk_emergency_gib", sa.Integer(), nullable=False, server_default="2"),
    )
    op.create_check_constraint(
        "ck_disk_emergency_gib",
        "system_settings",
        "disk_emergency_gib BETWEEN 1 AND 1024",
    )
    op.add_column(
        "system_settings",
        sa.Column("disk_recovery_gib", sa.Integer(), nullable=False, server_default="10"),
    )
    op.create_check_constraint(
        "ck_disk_recovery_gib",
        "system_settings",
        "disk_recovery_gib BETWEEN 1 AND 1024",
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "disk_cleanup_interval_hours",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    op.create_check_constraint(
        "ck_disk_cleanup_interval_hours",
        "system_settings",
        "disk_cleanup_interval_hours BETWEEN 1 AND 168",
    )
    op.add_column(
        "system_settings",
        sa.Column("disk_build_cache_max_gib", sa.Integer(), nullable=False, server_default="2"),
    )
    op.create_check_constraint(
        "ck_disk_build_cache_max_gib",
        "system_settings",
        "disk_build_cache_max_gib BETWEEN 1 AND 1024",
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "disk_stopped_container_hours",
            sa.Integer(),
            nullable=False,
            server_default="24",
        ),
    )
    op.create_check_constraint(
        "ck_disk_stopped_container_hours",
        "system_settings",
        "disk_stopped_container_hours BETWEEN 1 AND 8760",
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "task_session_retention_days",
            sa.Integer(),
            nullable=False,
            server_default="180",
        ),
    )
    op.create_check_constraint(
        "ck_task_session_retention_days",
        "system_settings",
        "task_session_retention_days BETWEEN 0 AND 3650",
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "chat_session_retention_days",
            sa.Integer(),
            nullable=False,
            server_default="180",
        ),
    )
    op.create_check_constraint(
        "ck_chat_session_retention_days",
        "system_settings",
        "chat_session_retention_days BETWEEN 0 AND 3650",
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "chat_history_retention_days",
            sa.Integer(),
            nullable=False,
            server_default="180",
        ),
    )
    op.create_check_constraint(
        "ck_chat_history_retention_days",
        "system_settings",
        "chat_history_retention_days BETWEEN 0 AND 3650",
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "session_temp_retention_hours",
            sa.Integer(),
            nullable=False,
            server_default="24",
        ),
    )
    op.create_check_constraint(
        "ck_session_temp_retention_hours",
        "system_settings",
        "session_temp_retention_hours BETWEEN 1 AND 8760",
    )
    op.create_check_constraint(
        "ck_disk_threshold_order",
        "system_settings",
        "disk_emergency_gib < disk_critical_gib AND disk_critical_gib < disk_warning_gib "
        "AND disk_recovery_gib >= disk_warning_gib",
    )
    days = int(os.environ.get("CHAT_HISTORY_RETENTION_DAYS", "180"))
    if not 0 <= days <= 3650:
        raise ValueError("CHAT_HISTORY_RETENTION_DAYS must be between 0 and 3650")
    op.execute(
        sa.text("UPDATE system_settings SET chat_history_retention_days = :days").bindparams(
            days=days
        )
    )
    op.execute(
        "UPDATE periodic_tasks SET interval_seconds = 3600 "
        "WHERE name = 'measure_volume_usage' AND interval_seconds = 900 AND updated_by IS NULL"
    )


def downgrade() -> None:
    op.execute("DELETE FROM periodic_tasks WHERE name = 'monitor_disk_space'")
    op.drop_constraint("ck_disk_build_reserve_gib", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_build_reserve_gib")
    op.drop_constraint("ck_disk_threshold_order", "system_settings", type_="check")
    op.drop_constraint("ck_session_temp_retention_hours", "system_settings", type_="check")
    op.drop_column("system_settings", "session_temp_retention_hours")
    op.drop_constraint("ck_chat_history_retention_days", "system_settings", type_="check")
    op.drop_column("system_settings", "chat_history_retention_days")
    op.drop_constraint("ck_chat_session_retention_days", "system_settings", type_="check")
    op.drop_column("system_settings", "chat_session_retention_days")
    op.drop_constraint("ck_task_session_retention_days", "system_settings", type_="check")
    op.drop_column("system_settings", "task_session_retention_days")
    op.drop_constraint("ck_disk_stopped_container_hours", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_stopped_container_hours")
    op.drop_constraint("ck_disk_build_cache_max_gib", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_build_cache_max_gib")
    op.drop_constraint("ck_disk_cleanup_interval_hours", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_cleanup_interval_hours")
    op.drop_constraint("ck_disk_recovery_gib", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_recovery_gib")
    op.drop_constraint("ck_disk_emergency_gib", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_emergency_gib")
    op.drop_constraint("ck_disk_critical_gib", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_critical_gib")
    op.drop_constraint("ck_disk_warning_gib", "system_settings", type_="check")
    op.drop_column("system_settings", "disk_warning_gib")
