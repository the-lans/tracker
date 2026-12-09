"""Пользовательский срок автоскрытия неактивных чатов."""

import sqlalchemy as sa

from alembic import op

revision = "aac120608002"
down_revision = "a9c120608001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "chat_auto_hide_days", sa.Integer(), nullable=False, server_default="14"
        ),
    )
    op.create_check_constraint(
        "ck_users_chat_auto_hide_days",
        "users",
        "chat_auto_hide_days BETWEEN 0 AND 3650",
    )


def downgrade() -> None:
    op.drop_constraint("ck_users_chat_auto_hide_days", "users", type_="check")
    op.drop_column("users", "chat_auto_hide_days")
