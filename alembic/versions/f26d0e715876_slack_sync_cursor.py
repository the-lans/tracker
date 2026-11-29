"""Восстановление пропущенных событий Slack."""

import sqlalchemy as sa
from alembic import op

revision = "f26d0e715876"
down_revision = "e15cfd604765"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "slack_connections",
        sa.Column(
            "last_sync_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.add_column("slack_connections", sa.Column("sync_started_at", sa.DateTime(timezone=True)))
    op.add_column("slack_connections", sa.Column("sync_error", sa.Text()))


def downgrade() -> None:
    for name in ("sync_error", "sync_started_at", "last_sync_at"):
        op.drop_column("slack_connections", name)
