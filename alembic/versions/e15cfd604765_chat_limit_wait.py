"""Отложенная попытка генерации ответа."""

import sqlalchemy as sa
from alembic import op

revision = "e15cfd604765"
down_revision = "d04bec5f4365"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("generation_next_attempt_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("chats", "generation_next_attempt_at")
