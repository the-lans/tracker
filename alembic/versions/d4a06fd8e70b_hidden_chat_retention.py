"""Сроки хранения скрытых чатов и привязка скрытого удалённого треда."""

import sqlalchemy as sa
from alembic import op

revision = "d4a06fd8e70b"
down_revision = "c3f95ec7d6fa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE chats SET hidden_at = updated_at WHERE hidden AND hidden_at IS NULL")
    for kind, default in (("direct", 15), ("thread", 30)):
        column = f"chat_hidden_{kind}_retention_days"
        op.add_column(
            "system_settings",
            sa.Column(column, sa.Integer(), nullable=False, server_default=str(default)),
        )
        op.create_check_constraint(
            f"ck_settings_chat_hidden_{kind}_days",
            "system_settings",
            f"{column} BETWEEN 1 AND 3650",
        )
    op.add_column("expired_slack_threads", sa.Column("hidden_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_chats_hidden_retention",
        "chats",
        ["hidden_at", "id"],
        postgresql_where=sa.text("hidden"),
    )


def downgrade() -> None:
    op.drop_index("ix_chats_hidden_retention", table_name="chats")
    op.drop_column("expired_slack_threads", "hidden_at")
    for kind in ("thread", "direct"):
        op.drop_constraint(f"ck_settings_chat_hidden_{kind}_days", "system_settings", type_="check")
        op.drop_column("system_settings", f"chat_hidden_{kind}_retention_days")
