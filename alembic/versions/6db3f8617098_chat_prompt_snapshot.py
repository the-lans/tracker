"""Зашифрованный снимок подстановок промпта чата."""

import sqlalchemy as sa
from alembic import op

revision = "6db3f8617098"
down_revision = "5ca2e7506987"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("generation_input_encrypted", sa.Text()))


def downgrade() -> None:
    op.drop_column("chats", "generation_input_encrypted")
