"""Личное скрытие чатов до нового прямого упоминания."""

import sqlalchemy as sa
from alembic import op

revision = "7ec4097281a9"
down_revision = "6db3f8617098"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column("hidden", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("chats", sa.Column("hidden_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("chats", "hidden_at")
    op.drop_column("chats", "hidden")
