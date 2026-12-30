"""Повторяемая адресная очистка воспроизводимых данных после завершения задачи."""

import sqlalchemy as sa
from alembic import op

revision = "fd1050000006"
down_revision = "fd1050000005"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("tasks", sa.Column("workspace_cache_cleaned_at", sa.DateTime(timezone=True)))
    op.add_column(
        "tasks", sa.Column("workspace_cache_cleanup_attempted_at", sa.DateTime(timezone=True))
    )
    op.add_column("tasks", sa.Column("workspace_cache_cleanup_cursor", sa.Text))
    op.create_index(
        "ix_tasks_pending_workspace_cache_cleanup",
        "tasks",
        [sa.text("workspace_cache_cleanup_attempted_at NULLS FIRST"), "finished_at", "id"],
        postgresql_where=sa.text("workspace_cache_cleaned_at IS NULL AND finished_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_tasks_pending_workspace_cache_cleanup", table_name="tasks")
    op.drop_column("tasks", "workspace_cache_cleanup_cursor")
    op.drop_column("tasks", "workspace_cache_cleanup_attempted_at")
    op.drop_column("tasks", "workspace_cache_cleaned_at")
