"""Сохранять привязку треда после очистки локальной истории."""

import sqlalchemy as sa
from alembic import op

revision = "075d920b1432"
down_revision = "f26d0e715876"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "expired_slack_threads",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("team_id", sa.String(64), primary_key=True),
        sa.Column("channel_id", sa.String(64), primary_key=True),
        sa.Column("thread_ts", sa.String(32), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("expired_slack_threads")
