"""Последний LLM-аккаунт сессии чата."""

import sqlalchemy as sa
from alembic import op

revision = "d04bec5f4365"
down_revision = "c93adb4e3254"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column(
            "llm_account_id", sa.Uuid(), sa.ForeignKey("llm_accounts.id", ondelete="SET NULL")
        ),
    )


def downgrade() -> None:
    op.drop_column("chats", "llm_account_id")
