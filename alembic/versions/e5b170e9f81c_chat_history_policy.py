"""Личная история и персональные исключения Slack."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "e5b170e9f81c"
down_revision = "f106a71c9201"
branch_labels = None
depends_on = None
# Только дополнительные поля; старый код работает с новой схемой без downgrade.
backward_compatible = True


def upgrade() -> None:
    op.add_column("chats", sa.Column("session_history_days", sa.Integer(), nullable=True))
    op.add_column(
        "chats",
        sa.Column("session_history_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "chat_direct_history_days",
            sa.Integer(),
            nullable=False,
            server_default="15",
        ),
    )
    op.create_check_constraint(
        "ck_settings_chat_history_days",
        "system_settings",
        "chat_direct_history_days BETWEEN 1 AND 3650",
    )
    op.add_column(
        "slack_connections",
        sa.Column(
            "excluded_channel_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    op.add_column(
        "slack_connections",
        sa.Column(
            "unavailable_reads",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "slack_connections",
        sa.Column(
            "channel_backfill",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("slack_connections", "channel_backfill")
    op.drop_column("chats", "session_history_expires_at")
    op.drop_column("chats", "session_history_days")
    op.drop_column("slack_connections", "unavailable_reads")
    op.drop_column("slack_connections", "excluded_channel_ids")
    op.drop_constraint("ck_settings_chat_history_days", "system_settings", type_="check")
    op.drop_column("system_settings", "chat_direct_history_days")
