"""Отдельный срок хранения логов проверок и отметка их очистки."""

import sqlalchemy as sa
from alembic import op

revision = "fd1050000005"
down_revision = "fd1050000004"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column(
            "test_logs_retention_hours",
            sa.Integer(),
            nullable=False,
            server_default="48",
        ),
    )
    op.create_check_constraint(
        "ck_test_logs_retention_hours",
        "system_settings",
        "test_logs_retention_hours BETWEEN 0 AND 8760",
    )
    op.add_column("test_runs", sa.Column("logs_cleaned_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("test_runs", "logs_cleaned_at")
    op.drop_constraint("ck_test_logs_retention_hours", "system_settings", type_="check")
    op.drop_column("system_settings", "test_logs_retention_hours")
