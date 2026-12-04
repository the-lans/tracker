"""
Предупреждения синхронизации, права Slack и время повтора события.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b2e84db6c5ed"
down_revision = "a1f73ca5b4dc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("slack_connections", sa.Column("sync_warning", sa.Text()))
    op.add_column("slack_connections", sa.Column("granted_scopes", postgresql.JSONB()))
    op.add_column(
        "slack_events", sa.Column("next_retry_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("slack_events", "next_retry_at")
    op.drop_column("slack_connections", "granted_scopes")
    op.drop_column("slack_connections", "sync_warning")
