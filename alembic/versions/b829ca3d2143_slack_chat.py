"""Состояние сессии чата и очередь Slack."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "b829ca3d2143"
down_revision = "a718b92c1032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for column in (
        sa.Column("slack_team_id", sa.String(64)),
        sa.Column("slack_channel_id", sa.String(64)),
        sa.Column("slack_thread_ts", sa.String(32)),
        sa.Column("slack_channel_type", sa.String(16)),
        sa.Column("session_id", sa.String(128)),
        sa.Column("generation_status", sa.String(30), nullable=False, server_default="idle"),
        sa.Column("generation_id", UUID(as_uuid=True)),
        sa.Column("generation_error", sa.Text()),
        sa.Column("generation_prompt", sa.Text()),
        sa.Column("generation_started_at", sa.DateTime(timezone=True)),
        sa.Column(
            "repository_versions", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
    ):
        op.add_column("chats", column)
    op.create_unique_constraint(
        "uq_chats_slack_thread",
        "chats",
        ["user_id", "slack_team_id", "slack_channel_id", "slack_thread_ts"],
    )
    for column in (
        sa.Column("slack_ts", sa.String(32)),
        sa.Column("slack_revision", sa.Numeric(24, 6)),
        sa.Column("deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("attachments", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    ):
        op.add_column("chat_messages", column)
    op.create_unique_constraint(
        "uq_chat_messages_slack_ts", "chat_messages", ["chat_id", "slack_ts"]
    )
    op.create_table(
        "slack_connections",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("team_id", sa.String(64), nullable=False, unique=True),
        sa.Column("slack_user_id", sa.String(64), nullable=False),
    )
    op.create_table(
        "slack_events",
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column("team_id", sa.String(64), nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("processing_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_slack_events_team_id", "slack_events", ["team_id"])


def downgrade() -> None:
    op.drop_table("slack_events")
    op.drop_table("slack_connections")
    op.drop_constraint("uq_chat_messages_slack_ts", "chat_messages", type_="unique")
    for name in ("attachments", "deleted", "slack_revision", "slack_ts"):
        op.drop_column("chat_messages", name)
    op.drop_constraint("uq_chats_slack_thread", "chats", type_="unique")
    for name in (
        "repository_versions",
        "generation_started_at",
        "generation_prompt",
        "generation_error",
        "generation_id",
        "generation_status",
        "session_id",
        "slack_channel_type",
        "slack_thread_ts",
        "slack_channel_id",
        "slack_team_id",
    ):
        op.drop_column("chats", name)
