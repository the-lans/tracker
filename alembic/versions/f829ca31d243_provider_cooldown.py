"""Отдельный срок реального отказа провайдера от общего расхода квоты."""

import sqlalchemy as sa
from alembic import op

revision = "f829ca31d243"
down_revision = "f718b920c132"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "llm_accounts",
        sa.Column("provider_rate_limit_resets_at", sa.DateTime(timezone=True), nullable=True),
    )
    # У старых блокировок источник неизвестен: не снимаем их общим опросом.
    op.execute(
        "UPDATE llm_accounts SET provider_rate_limit_resets_at = rate_limit_resets_at "
        "WHERE status = 'rate_limited'"
    )


def downgrade() -> None:
    op.drop_column("llm_accounts", "provider_rate_limit_resets_at")
