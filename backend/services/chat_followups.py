"""
Дополнительные сообщения в тот же поток; подтверждение доставки даёт SDK.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession
from clients.agent_types import InjectionDeliveryPendingError
from clients.claude_agent import InjectionRefusedError
from db.models.chats import Chat, ChatMessage
from db.models.users import User
from db.session import async_session_factory
from services.chat_prompts import render_chat_prompt
from services.chats import get_chat
from services.crypto import decrypt, encrypt
from services.errors import ConflictError, ExternalServiceError, NotFoundError, ValidationError

FOLLOWUP_POLL_SECONDS = 0.5
PENDING_FOLLOWUPS = ("queued", "injecting", "running")


async def queue_followup(
    db: AsyncSession, *, user: User, chat_id: uuid.UUID, generation_id: uuid.UUID, prompt: str
) -> Chat:
    prompt = prompt.strip()
    if not prompt:
        raise ValidationError("Введите дополнительный промпт")
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.generation_id != generation_id or chat.generation_status not in (
        "queued",
        "running",
        "awaiting_limit",
    ):
        raise ConflictError("Этот запуск уже завершается; отправьте промпт после обновления чата")
    await get_chat(db, user=user, chat_id=chat.id)
    rendered = await render_chat_prompt(db, chat=chat, text=prompt)
    db.add(
        ChatMessage(
            chat_id=chat.id,
            parent_generation_id=generation_id,
            author=user.email,
            content="",
            local_prompt=prompt,
            rendered_prompt=rendered.display,
            local_input_encrypted=encrypt(rendered.text),
            local_status="queued",
        )
    )
    await db.commit()
    await db.refresh(chat)
    return chat


def followup_query(chat_id: uuid.UUID, generation_id: uuid.UUID) -> sa.Select[ChatMessage]:
    return sa.select(ChatMessage).where(
        ChatMessage.chat_id == chat_id, ChatMessage.parent_generation_id == generation_id
    )


async def settle_followups(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    generation_id: uuid.UUID,
    status: str,
    error: str | None,
) -> None:
    await db.execute(
        sa.update(ChatMessage)
        .where(
            ChatMessage.chat_id == chat_id,
            ChatMessage.parent_generation_id == generation_id,
            ChatMessage.local_status.in_(PENDING_FOLLOWUPS),
        )
        .values(local_status=status, local_error=error, local_input_encrypted=None)
    )


class ChatFollowups:
    """
    Один отправитель на запуск; неизвестную доставку никогда не повторяем вслепую.
    """

    def __init__(
        self,
        chat_id: uuid.UUID,
        generation_id: uuid.UUID,
        session_factory: Callable[
            [], AbstractAsyncContextManager[AsyncSession]
        ] = async_session_factory,
    ) -> None:
        self.session_factory = session_factory
        self.chat_id = chat_id
        self.generation_id = generation_id

    async def _ack(self, message_id: str, status: str) -> None:
        async with self.session_factory() as db:
            await db.execute(
                sa.update(ChatMessage)
                .where(
                    ChatMessage.id == uuid.UUID(message_id),
                    ChatMessage.chat_id == self.chat_id,
                    ChatMessage.parent_generation_id == self.generation_id,
                    ChatMessage.local_status == "injecting",
                )
                .values(local_status=status)
            )
            await db.commit()

    async def taken(self, message_id: str) -> None:
        await self._ack(message_id, "injected")

    async def returned(self, message_id: str) -> None:
        await self._ack(message_id, "queued")

    async def watch(self, session: AgentSession) -> None:
        while True:
            await asyncio.sleep(FOLLOWUP_POLL_SECONDS)
            if session.injection_refusal() is not None:
                continue
            async with self.session_factory() as db:
                chat = await db.scalar(
                    sa.select(Chat)
                    .where(
                        Chat.id == self.chat_id,
                        Chat.generation_id == self.generation_id,
                        Chat.generation_status == "running",
                    )
                    .with_for_update()
                )
                if chat is None:
                    return
                # Соблюдаем порядок и ждём подтверждения предыдущего сообщения.
                pending = await db.scalar(
                    followup_query(self.chat_id, self.generation_id)
                    .where(ChatMessage.local_status.in_(("queued", "injecting")))
                    .order_by(ChatMessage.received_at, ChatMessage.id)
                    .limit(1)
                    .with_for_update()
                )
                if pending is None or pending.local_status == "injecting":
                    continue
                identity = str(pending.id)
                text = decrypt(pending.local_input_encrypted or "")
                pending.local_status = "injecting"
                await db.commit()
            try:
                await session.inject_prompt(text, identity)
            except InjectionRefusedError:
                await self.returned(identity)
            except InjectionDeliveryPendingError:
                # SDK сверит идентификатор с историей после завершения хода.
                pass

    async def reconcile(self, session: AgentSession) -> None:
        async with self.session_factory() as db:
            identities = set(
                str(value)
                for value in await db.scalars(
                    sa.select(ChatMessage.id).where(
                        ChatMessage.chat_id == self.chat_id,
                        ChatMessage.parent_generation_id == self.generation_id,
                        ChatMessage.local_status == "injecting",
                    )
                )
            )
        if identities:
            try:
                await session.reconcile_injections(identities)
            except Exception as exc:
                raise ExternalServiceError(
                    "Не удалось подтвердить доставку дополнительного промпта. "
                    "Сверка с историей модели недоступна; автоматический повтор отключён.",
                    is_transient=False,
                ) from exc
            async with self.session_factory() as db:
                unresolved = await db.scalar(
                    followup_query(self.chat_id, self.generation_id)
                    .where(ChatMessage.local_status == "injecting")
                    .limit(1)
                )
                if unresolved is not None:
                    raise ExternalServiceError(
                        "Не удалось подтвердить доставку дополнительного промпта. "
                        "Автоматический повтор отключён, чтобы не выполнить действие дважды.",
                        is_transient=False,
                    )

    async def next_turn(self, db: AsyncSession) -> ChatMessage | None:
        # Вызывается под блокировкой Chat в той же транзакции, что завершение запуска.
        pending = await db.scalar(
            followup_query(self.chat_id, self.generation_id)
            .where(ChatMessage.local_status == "queued")
            .order_by(ChatMessage.received_at, ChatMessage.id)
            .limit(1)
            .with_for_update()
        )
        if pending is not None:
            pending.local_status = "running"
        return pending
