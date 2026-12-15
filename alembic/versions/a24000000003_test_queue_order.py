"""Индекс порядка ожидания тестовых прогонов."""

from alembic import op

revision = "a24000000003"
down_revision = "a24000000002"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_index(
        "ix_test_runs_queue_order", "test_runs", ["status", "created_at", "id"]
    )


def downgrade() -> None:
    op.drop_index("ix_test_runs_queue_order", table_name="test_runs")
