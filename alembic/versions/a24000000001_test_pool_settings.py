"""Бюджет тестовой подсистемы и срок хранения кэша."""

import sqlalchemy as sa

from alembic import op

revision = "a24000000001"
down_revision = "acc120609004"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    for name, default in (
        ("test_memory_budget_mb", "3072"),
        ("test_max_parallel_runs", "3"),
        ("test_build_cache_ttl_hours", "24"),
    ):
        op.add_column(
            "system_settings",
            sa.Column(name, sa.Integer(), nullable=False, server_default=default),
        )
    op.create_check_constraint(
        "ck_test_budget",
        "system_settings",
        "test_memory_budget_mb BETWEEN 1024 AND 1048576",
    )
    op.create_check_constraint(
        "ck_test_parallel", "system_settings", "test_max_parallel_runs BETWEEN 1 AND 3"
    )
    op.create_check_constraint(
        "ck_test_cache_hours",
        "system_settings",
        "test_build_cache_ttl_hours BETWEEN 1 AND 8760",
    )


def downgrade() -> None:
    for name in ("ck_test_budget", "ck_test_parallel", "ck_test_cache_hours"):
        op.drop_constraint(name, "system_settings", type_="check")
    for name in (
        "test_memory_budget_mb",
        "test_max_parallel_runs",
        "test_build_cache_ttl_hours",
    ):
        op.drop_column("system_settings", name)
