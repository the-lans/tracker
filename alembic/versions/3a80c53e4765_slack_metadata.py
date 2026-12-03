"""Кеш профилей пользователей и названий диалогов Slack."""

import sqlalchemy as sa
from alembic import op

revision = "3a80c53e4765"
down_revision = "297fb42d3654"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slack_metadata",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("team_id", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("slack_id", sa.String(128), primary_key=True),
        sa.Column("name", sa.String(200)),
        sa.Column("avatar_url", sa.Text()),
        sa.Column("peer_id", sa.String(128)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_slack_metadata_expires_at", "slack_metadata", ["expires_at"])


def downgrade() -> None:
    op.drop_table("slack_metadata")
