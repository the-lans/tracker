"""
Отдельный журнал активности агента и общий бюджет полезных данных.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f106a71c9201"
down_revision = ("fa1050000001", "e5b17ae9f81c")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "node_logs",
        sa.Column("activity_expected_events", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "agent_activity_limit_mb",
            sa.Integer(),
            server_default="512",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_activity_limit_positive",
        "system_settings",
        "agent_activity_limit_mb BETWEEN 1 AND 1048576",
    )
    op.create_table(
        "agent_activity_usage",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payload_bytes", sa.BigInteger(), nullable=False),
    )
    op.execute("INSERT INTO agent_activity_usage (id, payload_bytes) VALUES (1, 0)")
    op.create_table(
        "agent_activity_journals",
        sa.Column(
            "node_log_id",
            sa.Uuid(),
            sa.ForeignKey("node_logs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("task_id", sa.Uuid(), sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("processed_events", sa.BigInteger(), nullable=False),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
        sa.Column("payload_bytes", sa.BigInteger(), nullable=False),
        sa.Column("truncated", sa.Boolean(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_agent_activity_journals_task_id", "agent_activity_journals", ["task_id"])
    op.create_index(
        "ix_agent_activity_journals_created_at",
        "agent_activity_journals",
        ["created_at"],
    )
    op.create_table(
        "agent_activity_events",
        sa.Column(
            "node_log_id",
            sa.Uuid(),
            sa.ForeignKey("agent_activity_journals.node_log_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sequence", sa.BigInteger(), primary_key=True),
        sa.Column("event_key", sa.String(200), nullable=False),
        sa.UniqueConstraint("node_log_id", "event_key"),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_bytes", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("node_logs", "activity_expected_events")
    op.drop_table("agent_activity_events")
    op.drop_table("agent_activity_journals")
    op.drop_table("agent_activity_usage")
    op.drop_constraint("ck_activity_limit_positive", "system_settings", type_="check")
    op.drop_column("system_settings", "agent_activity_limit_mb")
