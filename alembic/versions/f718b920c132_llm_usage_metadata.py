"""Состояние опроса и наличие окон лимита LLM-аккаунта."""

import sqlalchemy as sa
from alembic import op

revision = "f718b920c132"
down_revision = "e506f708a910"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("usage_5h_supported", "usage_week_supported"):
        op.add_column("llm_accounts", sa.Column(name, sa.Boolean(), nullable=True))
    for name in ("usage_plan", "usage_error"):
        op.add_column("llm_accounts", sa.Column(name, sa.String(), nullable=True))
    op.add_column(
        "llm_accounts", sa.Column("usage_attempted_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    for name in (
        "usage_attempted_at",
        "usage_error",
        "usage_plan",
        "usage_week_supported",
        "usage_5h_supported",
    ):
        op.drop_column("llm_accounts", name)
