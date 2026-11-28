"""Провайдер и уровень рассуждений CI-агентов."""

import sqlalchemy as sa
from alembic import op

revision = "d405e607f809"
down_revision = "c304d506e708"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("ci_agent_provider", sa.String(50), nullable=False, server_default="openai"),
    )
    op.add_column(
        "users",
        sa.Column("ci_agent_effort", sa.String(20), nullable=False, server_default="low"),
    )


def downgrade() -> None:
    op.drop_column("users", "ci_agent_effort")
    op.drop_column("users", "ci_agent_provider")
