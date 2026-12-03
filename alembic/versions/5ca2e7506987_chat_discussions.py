"""Локальные обсуждения с моделью внутри чатов."""

import sqlalchemy as sa
from alembic import op

revision = "5ca2e7506987"
down_revision = "4b91d64f5876"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column(
            "generation_mode", sa.String(20), nullable=False, server_default="draft"
        ),
    )
    for name in ("local_prompt", "local_status", "local_error", "rendered_prompt"):
        op.add_column("chat_messages", sa.Column(name, sa.Text()))
    op.add_column("chat_messages", sa.Column("received_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE chat_messages SET received_at = created_at")
    op.alter_column(
        "chat_messages",
        "received_at",
        nullable=False,
        server_default=sa.text("clock_timestamp()"),
    )
    op.create_index(
        "ix_chat_messages_received", "chat_messages", ["chat_id", "received_at", "id"]
    )


def downgrade() -> None:
    op.drop_column("chats", "generation_mode")
    op.drop_index("ix_chat_messages_received", table_name="chat_messages")
    for name in (
        "received_at",
        "rendered_prompt",
        "local_error",
        "local_status",
        "local_prompt",
    ):
        op.drop_column("chat_messages", name)
