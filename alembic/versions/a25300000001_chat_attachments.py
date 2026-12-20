"""
Вложения промпта, черновика и снимок подтверждённой отправки.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a25300000001"
down_revision = "a25200000001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    for name in ("prompt_attachments", "draft_attachments", "delivery_attachments"):
        op.add_column(
            "chats",
            sa.Column(
                name,
                postgresql.JSONB(),
                nullable=False,
                server_default=sa.text("'[]'::jsonb"),
            ),
        )


def downgrade() -> None:
    for name in ("delivery_attachments", "draft_attachments", "prompt_attachments"):
        op.drop_column("chats", name)
