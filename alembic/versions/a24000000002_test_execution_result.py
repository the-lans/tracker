"""
Отдельный результат команды для восстановления финализации без повторения тестов.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a24000000002"
down_revision = "a24000000001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "test_runs", sa.Column("execution_result", postgresql.JSONB(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("test_runs", "execution_result")
