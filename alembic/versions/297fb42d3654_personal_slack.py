"""Личные секреты и маршрутизация событий Slack."""

import sqlalchemy as sa
from alembic import op

revision = "297fb42d3654"
down_revision = "186ea31c2543"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("slack_connections", sa.Column("token_encrypted", sa.Text()))
    op.add_column("slack_connections", sa.Column("signing_secret_encrypted", sa.Text()))
    op.drop_constraint(
        "slack_connections_team_id_key", "slack_connections", type_="unique"
    )
    op.create_index("ix_slack_connections_team_id", "slack_connections", ["team_id"])
    op.alter_column("slack_events", "event_id", type_=sa.String(192))
    op.add_column(
        "slack_events",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE")),
    )
    op.create_index("ix_slack_events_user_id", "slack_events", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_slack_events_user_id", table_name="slack_events")
    op.drop_column("slack_events", "user_id")
    op.alter_column("slack_events", "event_id", type_=sa.String(128))
    op.drop_index("ix_slack_connections_team_id", table_name="slack_connections")
    op.create_unique_constraint(
        "slack_connections_team_id_key", "slack_connections", ["team_id"]
    )
    op.drop_column("slack_connections", "signing_secret_encrypted")
    op.drop_column("slack_connections", "token_encrypted")
