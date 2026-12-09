"""Сохранённые дополнительные промпты работающей сессии чата."""

import sqlalchemy as sa
from alembic import op

revision = "acc120609004"
down_revision = "abc120608003"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("chats", sa.Column("generation_draft_snapshot", sa.Text(), nullable=True))
    op.add_column("chat_messages", sa.Column("parent_generation_id", sa.Uuid(), nullable=True))
    op.add_column("chat_messages", sa.Column("local_input_encrypted", sa.Text(), nullable=True))
    op.create_index(
        "ix_chat_messages_parent_generation_id", "chat_messages", ["parent_generation_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_chat_messages_parent_generation_id", table_name="chat_messages")
    op.drop_column("chat_messages", "local_input_encrypted")
    op.drop_column("chat_messages", "parent_generation_id")
    op.drop_column("chats", "generation_draft_snapshot")
