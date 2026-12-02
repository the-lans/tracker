"""
Второй слой каталога сообщений Tracker: только переопределённые тексты.
"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base


class AgentPromptOverride(Base):
    __tablename__ = "agent_prompt_overrides"
    __table_args__ = (sa.CheckConstraint("revision > 0", name="ck_agent_prompt_revision"),)

    key: Mapped[str] = mapped_column(sa.String(100), primary_key=True)
    text: Mapped[str | None] = mapped_column(sa.Text)
    revision: Mapped[int] = mapped_column(sa.Integer)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
