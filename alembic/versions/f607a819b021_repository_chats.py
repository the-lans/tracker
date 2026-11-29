"""Доступность репозиториев для чатов."""

import sqlalchemy as sa
from alembic import op

revision = "f607a819b021"
down_revision = "e506f708a910"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "repositories",
        sa.Column("available_for_chats", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("repositories", "available_for_chats")
