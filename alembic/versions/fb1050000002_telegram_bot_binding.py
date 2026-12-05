"""
Привязка личного чата по имени Telegram-бота.
"""

import sqlalchemy as sa

from alembic import op

revision = "fb1050000002"
down_revision = "fa1050000001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column("deploy_telegram_bot_username", sa.String(), nullable=True),
    )
    op.add_column(
        "system_settings",
        sa.Column("deploy_telegram_binding", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("system_settings", "deploy_telegram_binding")
    op.drop_column("system_settings", "deploy_telegram_bot_username")
