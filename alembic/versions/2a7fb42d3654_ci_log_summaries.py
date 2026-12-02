"""
Сводки CI и причины прерываний отдельно от результата проверки.
"""

import sqlalchemy as sa
from alembic import op

revision = "2a7fb42d3654"
down_revision = "f93adb42e354"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("test_runs", sa.Column("log_artifact", sa.Text(), nullable=True))
    op.add_column("test_runs", sa.Column("summary", sa.Text(), nullable=True))
    op.add_column("test_runs", sa.Column("summary_error", sa.Text(), nullable=True))
    op.add_column("test_runs", sa.Column("termination_reason", sa.String(), nullable=True))


def downgrade() -> None:
    for name in ("termination_reason", "summary_error", "summary", "log_artifact"):
        op.drop_column("test_runs", name)
