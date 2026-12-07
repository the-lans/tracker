"""
Сохраняемый промпт редактора чата.

Revision ID: a7c120607001
Revises: a6c120612001
"""

import sqlalchemy as sa

from alembic import op

revision = "a7c120607001"
down_revision = "a6c120612001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("chats", sa.Column("reply_prompt", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("chats", "reply_prompt")
