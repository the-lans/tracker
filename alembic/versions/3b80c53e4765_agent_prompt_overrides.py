"""
Переопределения предустановленных сообщений Tracker.
"""

import sqlalchemy as sa
from alembic import op

revision = "3b80c53e4765"
down_revision = "2a7fb42d3654"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_prompt_overrides",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.Uuid(), sa.ForeignKey("users.id")),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("revision > 0", name="ck_agent_prompt_revision"),
    )


def downgrade() -> None:
    op.drop_table("agent_prompt_overrides")
