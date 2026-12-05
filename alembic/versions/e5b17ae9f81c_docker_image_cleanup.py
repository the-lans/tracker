"""
Состояние использования и политика очистки Docker-образов.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e5b17ae9f81c"
down_revision = "d4a06fd8e70b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "docker_image_states",
        sa.Column("engine_id", sa.String(), primary_key=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
    )
    op.add_column(
        "periodic_tasks",
        sa.Column("image_retention_days", sa.Integer(), nullable=False, server_default="7"),
    )
    op.add_column("periodic_tasks", sa.Column("last_result", sa.Text()))
    op.create_check_constraint(
        "ck_periodic_image_retention_days",
        "periodic_tasks",
        "image_retention_days BETWEEN 1 AND 3650",
    )


def downgrade() -> None:
    op.drop_constraint("ck_periodic_image_retention_days", "periodic_tasks", type_="check")
    op.drop_column("periodic_tasks", "last_result")
    op.drop_column("periodic_tasks", "image_retention_days")
    op.drop_table("docker_image_states")
