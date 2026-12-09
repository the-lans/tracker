"""Индекс последнего события источника для подавления повторов AppLogs."""

import sqlalchemy as sa

from alembic import op

revision = "abc120608003"
down_revision = "aac120608002"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_index(
        "ix_app_logs_source_created_at",
        "app_logs",
        ["source", sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_app_logs_source_created_at", table_name="app_logs")
