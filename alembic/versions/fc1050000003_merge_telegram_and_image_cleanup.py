"""
Объединение миграций Telegram-привязки и очистки Docker-образов.
"""

revision = "fc1050000003"
down_revision = ("fb1050000002", "e5b17ae9f81c")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
