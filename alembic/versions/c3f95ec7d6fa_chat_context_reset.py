"""Граница контекста и системный промпт чата."""

import sqlalchemy as sa
from alembic import op

revision = "c3f95ec7d6fa"
down_revision = "b2e84db6c5ed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("session_system_prompt", sa.Text()))
    op.add_column("chats", sa.Column("context_started_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("chats", "session_system_prompt")
    op.drop_column("chats", "context_started_at")
