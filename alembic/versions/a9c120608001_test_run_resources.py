"""
Диагностика ресурсов контейнеров тестового прогона.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a9c120608001"
down_revision = "a7c120607001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "test_runs", sa.Column("resource_usage", postgresql.JSONB(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("test_runs", "resource_usage")
