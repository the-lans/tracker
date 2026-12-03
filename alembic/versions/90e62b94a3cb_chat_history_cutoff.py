"""Граница очищенной истории чатов для повторной загрузки Slack."""

import sqlalchemy as sa
from alembic import op

revision = "90e62b94a3cb"
down_revision = "8fd51a8392ba"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("history_cleared_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("chats", "history_cleared_at")
