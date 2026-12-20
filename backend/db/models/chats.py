"""Личные чаты пользователя и сообщения в них."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.models.mixins import CreatedUpdatedAtMixin, UUIDPrimaryKeyMixin


class Chat(UUIDPrimaryKeyMixin, CreatedUpdatedAtMixin, Base):
    __tablename__ = "chats"
    __table_args__ = (
        sa.Index(
            "ix_chats_hidden_retention", "hidden_at", "id", postgresql_where=sa.text("hidden")
        ),
        sa.UniqueConstraint(
            "user_id",
            "slack_team_id",
            "slack_channel_id",
            "slack_thread_ts",
            name="uq_chats_slack_thread",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(sa.String(200))
    hidden: Mapped[bool] = mapped_column(sa.Boolean, default=False, server_default=sa.false())
    hidden_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    # Зафиксированное начало дня «Дейли» на момент последнего сброса контекста.
    context_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    history_cleared_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    draft: Mapped[str] = mapped_column(sa.Text, default="", server_default="")
    prompt_attachments: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    draft_attachments: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    delivery_attachments: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    reply_prompt: Mapped[str] = mapped_column(sa.Text, default="", server_default="")
    slack_team_id: Mapped[str | None] = mapped_column(sa.String(64))
    slack_channel_id: Mapped[str | None] = mapped_column(sa.String(64))
    slack_thread_ts: Mapped[str | None] = mapped_column(sa.String(32))
    slack_channel_type: Mapped[str | None] = mapped_column(sa.String(16))
    session_history_days: Mapped[int | None] = mapped_column(sa.Integer)
    session_history_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    session_system_prompt: Mapped[str | None] = mapped_column(sa.Text)
    session_id: Mapped[str | None] = mapped_column(sa.String(128))
    llm_account_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("llm_accounts.id", ondelete="SET NULL")
    )
    generation_status: Mapped[str] = mapped_column(
        sa.String(30), default="idle", server_default="idle"
    )
    generation_mode: Mapped[str] = mapped_column(
        sa.String(20), default="draft", server_default="draft"
    )
    generation_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid())
    response_completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    unread_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    generation_error: Mapped[str | None] = mapped_column(sa.Text)
    generation_input_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    generation_draft_snapshot: Mapped[str | None] = mapped_column(sa.Text)
    generation_prompt: Mapped[str | None] = mapped_column(sa.Text)
    generation_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    generation_next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    delivery_status: Mapped[str | None] = mapped_column(sa.String(20))
    delivery_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    delivery_text: Mapped[str | None] = mapped_column(sa.Text)
    delivery_error: Mapped[str | None] = mapped_column(sa.Text)
    repository_versions: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )


class ChatMessage(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "chat_messages"
    token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    __table_args__ = (
        sa.Index("ix_chat_messages_chat_created", "chat_id", "created_at", "id"),
        sa.Index("ix_chat_messages_received", "chat_id", "received_at", "id"),
        sa.UniqueConstraint("chat_id", "slack_ts", name="uq_chat_messages_slack_ts"),
    )

    chat_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("chats.id", ondelete="CASCADE"))
    parent_generation_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(), index=True)
    local_input_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    local_prompt: Mapped[str | None] = mapped_column(sa.Text)
    local_status: Mapped[str | None] = mapped_column(sa.Text)
    local_error: Mapped[str | None] = mapped_column(sa.Text)
    rendered_prompt: Mapped[str | None] = mapped_column(sa.Text)
    received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()")
    )
    content: Mapped[str] = mapped_column(sa.Text)
    author: Mapped[str] = mapped_column(sa.String(200))
    slack_ts: Mapped[str | None] = mapped_column(sa.String(32))
    slack_blocks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    slack_revision: Mapped[Decimal | None] = mapped_column(sa.Numeric(24, 6))
    deleted: Mapped[bool] = mapped_column(sa.Boolean, default=False, server_default=sa.false())
    attachments: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    reactions: Mapped[list[dict[str, str | int]]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class SlackConnection(Base):
    """Личное подключение Slack с зашифрованными секретами."""

    __tablename__ = "slack_connections"
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    team_id: Mapped[str] = mapped_column(sa.String(64), index=True)
    slack_user_id: Mapped[str] = mapped_column(sa.String(64))
    token_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    signing_secret_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    last_sync_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    sync_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    sync_error: Mapped[str | None] = mapped_column(sa.Text)
    sync_warning: Mapped[str | None] = mapped_column(sa.Text)
    granted_scopes: Mapped[list[str] | None] = mapped_column(JSONB)
    excluded_channel_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=sa.text("'[]'::jsonb")
    )
    channel_backfill: Mapped[dict[str, str]] = mapped_column(
        JSONB, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    unavailable_reads: Mapped[dict[str, dict[str, str]]] = mapped_column(
        JSONB, default=dict, server_default=sa.text("'{}'::jsonb")
    )


class ExpiredSlackThread(Base):
    """Минимальная привязка треда после удаления локальной истории."""

    __tablename__ = "expired_slack_threads"
    hidden_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    team_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    channel_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    thread_ts: Mapped[str] = mapped_column(sa.String(32), primary_key=True)


class SlackEvent(Base):
    """Долговечная очередь событий до подтверждения их обработки."""

    __tablename__ = "slack_events"
    event_id: Mapped[str] = mapped_column(sa.String(192), primary_key=True)
    team_id: Mapped[str] = mapped_column(sa.String(64), index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(sa.String(20), default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(sa.Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(sa.Text)
    processing_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    next_retry_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class SlackMetadata(Base):
    """Кеш имён и аватаров в пределах личного подключения и workspace."""

    __tablename__ = "slack_metadata"
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    team_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    slack_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    name: Mapped[str | None] = mapped_column(sa.String(200))
    avatar_url: Mapped[str | None] = mapped_column(sa.Text)
    peer_id: Mapped[str | None] = mapped_column(sa.String(128))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), index=True)
