"""Настройки Telegram-уведомлений деплоя."""

import sqlalchemy as sa
from alembic import op

revision = "fa1050000001"
down_revision = "d4a06fd8e70b"
branch_labels = None
depends_on = None
# Только дополнительные поля: предыдущий код продолжает работать с новой схемой.
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column(
            "deploy_telegram_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "deploy_telegram_waiting_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    for name in ("deploy_telegram_channel", "deploy_telegram_token_encrypted"):
        op.add_column("system_settings", sa.Column(name, sa.Text(), nullable=True))
    op.add_column(
        "system_settings",
        sa.Column("deploy_telegram_templates", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    for name in (
        "deploy_telegram_templates",
        "deploy_telegram_token_encrypted",
        "deploy_telegram_channel",
        "deploy_telegram_waiting_enabled",
        "deploy_telegram_enabled",
    ):
        op.drop_column("system_settings", name)
