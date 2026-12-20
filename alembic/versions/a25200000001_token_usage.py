"""
Токены и условная стоимость запусков нод и обсуждений.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a25200000001"
down_revision = "a25100000001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_index("ix_node_logs_node_started", "node_logs", ["node_id", "started_at"])
    for table in ("node_logs", "chat_messages"):
        op.add_column(
            table, sa.Column("token_usage", postgresql.JSONB(), nullable=True)
        )
    op.create_table(
        "token_usage_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column(
            "node_log_id", sa.Uuid(), sa.ForeignKey("node_logs.id", ondelete="CASCADE")
        ),
        sa.Column(
            "chat_message_id",
            sa.Uuid(),
            sa.ForeignKey("chat_messages.id", ondelete="CASCADE"),
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("measurement", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("request_id", "model", name="uq_token_usage_request_model"),
        sa.CheckConstraint(
            "(node_log_id IS NOT NULL)::int + (chat_message_id IS NOT NULL)::int = 1",
            name="ck_token_usage_parent",
        ),
    )
    op.create_index(
        "ix_token_usage_events_node_log_id", "token_usage_events", ["node_log_id"]
    )
    op.create_index(
        "ix_token_usage_events_chat_message_id",
        "token_usage_events",
        ["chat_message_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_node_logs_node_started", table_name="node_logs")
    op.drop_table("token_usage_events")
    for table in ("chat_messages", "node_logs"):
        op.drop_column(table, "token_usage")
