"""
Измерения SDK по обращениям, отдельно от текста ответов.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.models.mixins import JsonValue, UUIDPrimaryKeyMixin


class TokenUsageEvent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "token_usage_events"
    __table_args__ = (
        sa.UniqueConstraint("request_id", "model", name="uq_token_usage_request_model"),
        sa.CheckConstraint(
            "(node_log_id IS NOT NULL)::int + (chat_message_id IS NOT NULL)::int = 1",
            name="ck_token_usage_parent",
        ),
    )

    request_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid())
    node_log_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("node_logs.id", ondelete="CASCADE"), index=True
    )
    chat_message_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("chat_messages.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(sa.String(32))
    model: Mapped[str] = mapped_column(sa.String(200))
    measurement: Mapped[JsonValue] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
