"""
Единые локальные и GitLab-прогоны, идентичность и история попыток.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a25100000001"
down_revision = "a25000000001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "test_runs",
        sa.Column("provider", sa.String(), server_default="tracker", nullable=False),
    )
    op.add_column("test_runs", sa.Column("identity", sa.String(64)))
    op.add_column("test_runs", sa.Column("revision", sa.String(64)))
    op.add_column("test_runs", sa.Column("remote", postgresql.JSONB(none_as_null=True)))
    op.add_column(
        "test_runs",
        sa.Column("attempts", postgresql.JSONB(), server_default="[]", nullable=False),
    )
    op.create_unique_constraint("uq_test_runs_identity", "test_runs", ["task_id", "identity"])
    op.create_index(
        "ix_test_runs_remote_due",
        "test_runs",
        ["provider", "status", "next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_test_runs_remote_due", table_name="test_runs")
    op.drop_constraint("uq_test_runs_identity", "test_runs", type_="unique")
    for name in ("attempts", "remote", "revision", "identity", "provider"):
        op.drop_column("test_runs", name)
