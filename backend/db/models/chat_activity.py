"""Журнал конкретной попытки генерации чата."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.models.mixins import JsonValue


class ChatActivityJournal(Base):
    __tablename__ = "chat_activity_journals"
    generation_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(), primary_key=True)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("chats.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), index=True
    )
    processed_events: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    last_sequence: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    payload_bytes: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    truncated: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    deleted: Mapped[bool] = mapped_column(sa.Boolean, default=False)


class ChatActivityEvent(Base):
    __tablename__ = "chat_activity_events"
    generation_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("chat_activity_journals.generation_id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    event_key: Mapped[str] = mapped_column(sa.String(200))
    __table_args__ = (sa.UniqueConstraint("generation_id", "event_key"),)
    payload: Mapped[JsonValue] = mapped_column(JSONB)
    payload_bytes: Mapped[int] = mapped_column(sa.Integer)
