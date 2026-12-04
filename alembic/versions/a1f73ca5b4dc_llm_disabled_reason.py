"""Причина автоматического отключения LLM-аккаунта."""

import sqlalchemy as sa
from alembic import op

revision = "a1f73ca5b4dc"
down_revision = "90e62b94a3cb"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("llm_accounts", sa.Column("disabled_reason", sa.Text()))


def downgrade() -> None:
    op.drop_column("llm_accounts", "disabled_reason")
