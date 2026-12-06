"""Формат сообщений, прочтение и журналы активности чатов.

Revision ID: a6c120612001
Revises: e5b170e9f81c
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a6c120612001"
down_revision = "e5b170e9f81c"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column("response_completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "chat_messages",
        sa.Column(
            "slack_blocks",
            JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_table(
        "chat_activity_journals",
        sa.Column("generation_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "chat_id",
            sa.Uuid(),
            sa.ForeignKey("chats.id", ondelete="CASCADE"),
            nullable=False,
        ),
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
    op.create_index(
        "ix_chat_activity_journals_chat_id", "chat_activity_journals", ["chat_id"]
    )
    op.create_index(
        "ix_chat_activity_journals_created_at", "chat_activity_journals", ["created_at"]
    )
    op.create_table(
        "chat_activity_events",
        sa.Column(
            "generation_id",
            sa.Uuid(),
            sa.ForeignKey("chat_activity_journals.generation_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sequence", sa.BigInteger(), primary_key=True),
        sa.Column("event_key", sa.String(200), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("payload_bytes", sa.Integer(), nullable=False),
        sa.UniqueConstraint("generation_id", "event_key"),
    )
    op.add_column(
        "chats", sa.Column("unread_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "chats", sa.Column("read_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("chats", "response_completed_at")
    op.drop_column("chat_messages", "slack_blocks")
    op.drop_table("chat_activity_events")
    op.drop_table("chat_activity_journals")
    op.drop_column("chats", "read_at")
    op.drop_column("chats", "unread_at")
