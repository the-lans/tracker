"""Личные имя и email Git в профиле пользователя; прежняя версия их не читает."""

from alembic import op

revision = "fd1050000004"
down_revision = "a25300000001"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS git_user_name varchar(200)")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS git_user_email varchar(254)")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS git_user_email")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS git_user_name")
