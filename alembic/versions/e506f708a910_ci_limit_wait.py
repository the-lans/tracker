"""Отложенное возобновление CI без занятия процесса воркера."""

import sqlalchemy as sa
from alembic import op

revision = "e506f708a910"
down_revision = "d405e607f809"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("test_runs", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("test_runs", "next_attempt_at")
