"""
Отдельный журнал активности; итоговый ответ и история CLI сюда не входят.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.models.mixins import JsonValue


class AgentActivityJournal(Base):
    __tablename__ = "agent_activity_journals"

    node_log_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("node_logs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    task_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("tasks.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.func.now(),
        index=True,
    )
    processed_events: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    last_sequence: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    payload_bytes: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    truncated: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    deleted: Mapped[bool] = mapped_column(sa.Boolean, default=False)


class AgentActivityEvent(Base):
    __tablename__ = "agent_activity_events"

    node_log_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("agent_activity_journals.node_log_id", ondelete="CASCADE"),
        primary_key=True,
    )
    sequence: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    event_key: Mapped[str] = mapped_column(sa.String(200))
    __table_args__ = (sa.UniqueConstraint("node_log_id", "event_key"),)

    payload: Mapped[JsonValue] = mapped_column(JSONB)
    payload_bytes: Mapped[int] = mapped_column(sa.Integer)


class AgentActivityUsage(Base):
    __tablename__ = "agent_activity_usage"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    payload_bytes: Mapped[int] = mapped_column(sa.BigInteger, default=0)
