"""Стартовый LLM-аккаунт пользователя для чатов."""

import sqlalchemy as sa
from alembic import op

revision = "8fd51a8392ba"
down_revision = "7ec4097281a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("chat_start_llm_account_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_users_chat_start_llm_account",
        "users",
        "llm_accounts",
        ["chat_start_llm_account_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_users_chat_start_llm_account", "users", type_="foreignkey")
    op.drop_column("users", "chat_start_llm_account_id")
