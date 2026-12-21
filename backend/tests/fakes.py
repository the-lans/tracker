"""Общие тестовые двойники — не файл с тестами, поэтому не подхватывается pytest
(имя не начинается с ``test_``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING

from claude_agent_sdk import (
    AssistantMessage,
    Message,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    TextBlock,
    UserMessage,
)
from claude_agent_sdk.types import AssistantMessageError, RateLimitStatus

from db.models.enums import NodeType, ReasoningEffort
from services.llm_account_choice import NoLlmAccountAvailableError
from services.llm_routing import TurnPlan, TurnRoute
from services.plan_execution import PLAN_RESULT_PROTOCOL

if TYPE_CHECKING:
    import pytest


def make_result_message(
    *, is_error: bool = False, session_id: str = "sess-1", terminal_reason: str | None = None
) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=80,
        is_error=is_error,
        terminal_reason=terminal_reason,
        num_turns=1,
        session_id=session_id,
        result="итоговый результат" if not is_error else None,
    )


def make_assistant_error(error: AssistantMessageError, text: str = "") -> AssistantMessage:
    """Сообщение ассистента с типом ошибки, как его присылает CLI (раздел 17.3)."""
    return AssistantMessage(content=[TextBlock(text=text)], model="claude", error=error)


def make_text_delta(text: str, *, parent_tool_use_id: str | None = None) -> StreamEvent:
    """Частичное сообщение SDK (`include_partial_messages`) с фрагментом текста."""
    return StreamEvent(
        uuid="evt",
        session_id="sess-1",
        event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
        parent_tool_use_id=parent_tool_use_id,
    )


def make_text_block_start(*, parent_tool_use_id: str | None = None) -> StreamEvent:
    """Частичное сообщение SDK: начало нового текстового блока ответа."""
    return StreamEvent(
        uuid="evt",
        session_id="sess-1",
        event={"type": "content_block_start", "content_block": {"type": "text", "text": ""}},
        parent_tool_use_id=parent_tool_use_id,
    )


def make_rate_limit_event(
    status: RateLimitStatus,
    *,
    resets_at: int | None = None,
) -> RateLimitEvent:
    """Событие лимита, которое CLI присылает в поток сессии."""
    return RateLimitEvent(
        rate_limit_info=RateLimitInfo(status=status, resets_at=resets_at),
        uuid="rl",
        session_id="sess-1",
    )


class FakeClaudeAgentClient:
    """Двойник `ClaudeAgentClientProtocol` (см. `clients/claude_agent.py`).

    ``messages_per_query`` — список последовательностей сообщений, по одной
    на каждый ожидаемый вызов `query()`, в порядке вызовов.
    ``failures_per_query`` — исключение, которым «падает процесс CLI» при
    чтении ответа на вызов `query()` с данным номером (с нуля);
    ``failures_mid_turn`` — то же, но после уже отданной части ответа, вместо
    `ResultMessage`.
    """

    def __init__(
        self,
        messages_per_query: list[list[Message]],
        *,
        on_query: Callable[[], Awaitable[None]] | None = None,
        failures_per_query: dict[int, Exception] | None = None,
        failures_mid_turn: dict[int, Exception] | None = None,
    ) -> None:
        self.prompt_texts: dict[str, str] = {}
        self._messages_per_query = messages_per_query
        self._failures_per_query = failures_per_query or {}
        self._failures_mid_turn = failures_mid_turn or {}
        # Симулирует побочный эффект callback'а разрешений SDK (раздел 9.6),
        # который в реальности мутирует БД ВНУТРИ обработки одного query() —
        # используется тестами `plan_prompt` (см. `test_nodes_dispatch.py`).
        self._on_query = on_query
        self.connected = False
        self.disconnected = False
        self.interrupted = False
        self.queries: list[str] = []
        self.concurrent_calls = 0
        self.max_observed_concurrency = 0
        self.permission_modes: list[str] = []
        self.message_delay_seconds = 0.01
        # Пауза перед сообщением хода по его номеру (с нуля); остальные — `message_delay_seconds`.
        self.message_delays: dict[int, float] = {}
        # Влитые посреди хода сообщения (раздел 7.3): как их ведёт CLI. Пока не взяты,
        # лежат в `_pending_injections`; взятое возвращается «эхом» `UserMessage`
        # перед следующим сообщением хода, если не `hold_injections`.
        self.injected: list[tuple[str, str]] = []
        self.cancelled_injections: list[str] = []
        self.hold_injections = False
        # `cancel_injected_message` отвечает «поздно» (агент уже взял сообщение).
        self.refuse_cancel = False
        # Сообщения хода, который CLI начинает сам из влитого, не взятого к концу хода.
        self.followup_turn: list[Message] = []
        self._pending_injections: dict[str, str] = {}
        self._stream: list[Message] = []

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def interrupt(self) -> None:
        self.interrupted = True

    async def set_permission_mode(self, mode: str) -> None:
        self.permission_modes.append(mode)

    async def inject_message(self, text: str, message_id: str) -> None:
        self.injected.append((text, message_id))
        self._pending_injections[message_id] = text

    async def cancel_injected_message(self, message_id: str) -> bool:
        if self.refuse_cancel or message_id not in self._pending_injections:
            return False
        del self._pending_injections[message_id]
        self.cancelled_injections.append(message_id)
        return True

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)
        index = len(self.queries) - 1
        if index < len(self._messages_per_query):
            messages = self._messages_per_query[index]
            # Успешный тестовый агент соблюдает контракт финального ответа реализации.
            # Явно заданный result сохраняется для отрицательных сценариев.
            if PLAN_RESULT_PROTOCOL in prompt:
                messages = [
                    dataclasses.replace(
                        message,
                        result=json.dumps(
                            {
                                "protocol": PLAN_RESULT_PROTOCOL,
                                "status": "completed",
                                "summary": "Реализация выполнена",
                            }
                        ),
                    )
                    if isinstance(message, ResultMessage)
                    and not message.is_error
                    and message.result == "итоговый результат"
                    else message
                    for message in messages
                ]
            else:
                # Обычный фейк SDK возвращает финальный текст в ResultMessage.
                # Явный result теста не подменяется; прямые пользователи
                # make_result_message (например, CI-агент) сохраняют прежний контракт.
                own_text = "\n\n".join(
                    block.text
                    for item in messages
                    if isinstance(item, AssistantMessage) and item.parent_tool_use_id is None
                    for block in item.content
                    if isinstance(block, TextBlock) and block.text
                )
                messages = [
                    dataclasses.replace(message, result=own_text)
                    if isinstance(message, ResultMessage)
                    and not message.is_error
                    and message.result == "итоговый результат"
                    else message
                    for message in messages
                ]
            self._stream.extend(messages)
        if self._on_query is not None:
            await self._on_query()

    async def receive_response(self) -> AsyncIterator[Message]:
        """Как в SDK: читает общий поток сообщений до первого `ResultMessage`.

        Недочитанный хвост прерванного хода остаётся в потоке и достанется
        следующему чтению — ровно та ситуация, ради которой существует
        `ClaudeCodeSession.abort_turn`.
        """
        failure = self._failures_per_query.get(len(self.queries) - 1)
        if failure is not None:
            raise failure
        self.concurrent_calls += 1
        self.max_observed_concurrency = max(self.max_observed_concurrency, self.concurrent_calls)
        try:
            mid_turn_failure = self._failures_mid_turn.get(len(self.queries) - 1)
            index = 0
            while self._stream:
                await asyncio.sleep(self.message_delays.get(index, self.message_delay_seconds))
                index += 1
                if mid_turn_failure is not None and isinstance(self._stream[0], ResultMessage):
                    raise mid_turn_failure
                if self._pending_injections and not self.hold_injections:
                    message_id, text = next(iter(self._pending_injections.items()))
                    del self._pending_injections[message_id]
                    yield UserMessage(content=text, uuid=message_id)
                message = self._stream.pop(0)
                yield message
                if isinstance(message, ResultMessage):
                    if self._pending_injections and self.followup_turn:
                        self._stream.extend(self.followup_turn)
                        self._pending_injections.clear()
                    return
        finally:
            self.concurrent_calls -= 1


def patch_plan_mode_signals(
    monkeypatch: pytest.MonkeyPatch,
    wait: Callable[..., Awaitable[bool]],
) -> None:
    """
    Подмена подписки `services.plan_mode` на сигналы задачи: каждое ожидание
    сигнала — вызов ``wait`` (ход пользователя в тесте).
    """

    @asynccontextmanager
    async def signals(*_args: object, **_kwargs: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(wait=wait)

    monkeypatch.setattr("services.plan_mode.subscribe_task_signal", signals)
    # Решения plan mode не проверяют maintenance; его реальные сценарии тестируются отдельно.
    async def maintenance_is_inactive() -> None:
        return None

    monkeypatch.setattr("services.plan_mode.wait_for_maintenance_end", maintenance_is_inactive)
    monkeypatch.setattr("services.maintenance.wait_for_maintenance_end", maintenance_is_inactive)


FAKE_ROUTE = TurnRoute(
    account_id=uuid.UUID("00000000-0000-4000-8000-000000000001"),
    prefix="acc-000000000001",
    model="claude-opus-5-5",
    effort=ReasoningEffort.HIGH,
    provider_effort=ReasoningEffort.HIGH,
)


class FakeTurnRouter:
    """
    Двойник `TurnRouter` (`services/account_router.py`): всегда один маршрут;
    ``available=False`` — у автора нет ни одного `active` аккаунта;
    ``compact_with`` — маршрут сжатия контекста перед каждым ходом.
    """

    def __init__(
        self,
        route: TurnRoute = FAKE_ROUTE,
        *,
        transient: bool | None = None,
        available: bool = True,
        compact_with: TurnRoute | None = None,
    ) -> None:
        self.route_value = route
        self.transient = transient
        self.available = available
        self.compact_with = compact_with
        self.routed: list[tuple[ReasoningEffort | None, NodeType | None]] = []
        self.boundaries: list[tuple[bool, bool]] = []
        self.compactions: list[bool] = []
        self.errors: list[tuple[TurnRoute, str | None]] = []

    async def plan_turn(
        self,
        *,
        effort: ReasoningEffort | None,
        node_type: NodeType | None,
        boundary: bool,
        has_history: bool,
    ) -> TurnPlan:
        self.routed.append((effort, node_type))
        self.boundaries.append((boundary, has_history))
        if not self.available:
            raise NoLlmAccountAvailableError
        return TurnPlan(route=self.route_value, compact_with=self.compact_with)

    async def prepare_handoff(self, route: TurnRoute) -> None:
        return None

    async def finish_compaction(self, plan: TurnPlan, *, succeeded: bool) -> None:
        assert plan.compact_with is not None
        self.compactions.append(succeeded)

    async def report_error(self, route: TurnRoute, assistant_error: str | None) -> bool | None:
        self.errors.append((route, assistant_error))
        return self.transient
