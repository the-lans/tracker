"""Защита от повторной отправки ответа в Slack."""

import sqlalchemy as sa
from alembic import op

revision = "c93adb4e3254"
down_revision = "b829ca3d2143"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("delivery_status", sa.String(20)))
    op.add_column("chats", sa.Column("delivery_started_at", sa.DateTime(timezone=True)))
    op.add_column("chats", sa.Column("delivery_text", sa.Text()))
    op.add_column("chats", sa.Column("delivery_error", sa.Text()))


def downgrade() -> None:
    for name in ("delivery_error", "delivery_text", "delivery_started_at", "delivery_status"):
        op.drop_column("chats", name)
