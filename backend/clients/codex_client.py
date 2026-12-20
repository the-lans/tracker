"""
Реализация общего клиента через Codex SDK.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openai_codex.errors import InvalidRequestError

from clients.agent_client import COMPACT_COMMAND, AgentClient, ClientCallbacks
from clients.agent_timing import UserWaitClock
from clients.agent_types import (
    AgentError,
    AgentFailure,
    Capabilities,
    InjectionDeliveryPendingError,
    SessionRef,
    TurnPayload,
    TurnResult,
)
from clients.claude_agent import InjectionRefusedError
from clients.codex_agent import CodexRuntime, CodexRuntimeConfig, codex_failure
from clients.codex_prompts import expand_command
from services.agent_metrics import TurnProgress
from services.codex_token_usage import CodexTokenCounter
from services.model_request_budget import model_request_budget

if TYPE_CHECKING:
    from services.llm_routing import TurnRoute


ACTIVITY_CALLBACK_TIMEOUT_SECONDS = 0.01
INTERRUPT_TIMEOUT_SECONDS = 5
INJECTION_ACK_TIMEOUT_SECONDS = 3
MILLISECONDS_PER_SECOND = 1000


class CodexClient(AgentClient):
    capabilities = Capabilities(retract=False)

    @property
    def progress(self) -> TurnProgress:
        return self.turn_progress

    def set_wait_clock(self, clock: UserWaitClock) -> None:
        self.user_wait_clock = clock

    def __init__(self, config: CodexRuntimeConfig, callbacks: ClientCallbacks) -> None:
        self.runtime = CodexRuntime(config)
        self.callbacks = callbacks
        self.turn_progress = TurnProgress()
        self.user_wait_clock = UserWaitClock()
        self._text: list[str] = []
        self._pending = ""
        self._mode: str | None = None
        self._running = False
        self._needs_resume = bool(config.resume)
        self._route: TurnRoute | None = None
        self._injections: set[str] = set()
        self._token_counter = CodexTokenCounter()
        self._usage_is_fresh = not bool(config.resume)

    @property
    def session_ref(self) -> SessionRef | None:
        native_id = self.runtime.native_id
        return SessionRef("codex", native_id) if native_id else None

    async def connect(self) -> None:
        await self.runtime.connect()

    async def disconnect(self) -> None:
        await self.runtime.close()
        self._needs_resume = bool(self.runtime.native_id)
        await self.reconcile_injections(set(self._injections))

    async def run(self, prompt: str, *, route: TurnRoute | None = None) -> TurnResult:
        limit = self.runtime.config.max_turns
        if limit is None or prompt.strip() == COMPACT_COMMAND:
            return await self._run(prompt, route=route)
        token = self.runtime.config.env.get("ANTHROPIC_AUTH_TOKEN", "")
        async with model_request_budget(token, limit) as budget:
            try:
                return await self._run(prompt, route=route)
            except BaseException:
                # CLI не должен продолжать запросы после снятия ограничения.
                await self.runtime.close()
                raise
            finally:
                if await budget.exceeded():
                    raise AgentError(
                        "Превышено число запросов модели в прогоне",
                        failure=AgentFailure("turn_limit", False, "runtime"),
                    )

    async def _run(self, prompt: str, *, route: TurnRoute | None = None) -> TurnResult:
        self._route = route
        if route is None:
            raise AgentError("Для хода Codex не выбран маршрут модели")
        if prompt.strip() != COMPACT_COMMAND:
            prompt = expand_command(
                prompt, self.runtime.config.instruction_root or Path(self.runtime.config.cwd)
            )
        if prompt.strip() == COMPACT_COMMAND and self.session_ref is None:
            return TurnResult("", TurnPayload(session_id="", num_turns=0), route=route)
        await self.connect()
        if self._needs_resume:
            await self.runtime.open_thread(model=route.model, mode=self._mode)
            self._needs_resume = False
        if prompt.strip() == COMPACT_COMMAND:
            await self.compact()
            assert self.session_ref is not None
            return TurnResult("", TurnPayload(session_id=self.session_ref.encode()), route=route)
        self._text, self._pending = [], ""
        self.turn_progress = TurnProgress()
        self._running = True
        started = time.monotonic()
        final: str | None = None
        failure: AgentFailure | None = None
        provider_message: str | None = None
        status = "failed"
        usage: dict[str, Any] | None = None
        self._token_counter.start(fresh=self._usage_is_fresh)
        self._usage_is_fresh = False
        responses = 0
        stream_retries = 0
        try:
            async for event in self.runtime.events(
                prompt, model=route.model, effort=route.provider_effort.value, mode=self._mode
            ):
                data = event.payload
                self.turn_progress.mark_activity(
                    time.monotonic(), self.user_wait_clock.waited_seconds()
                )
                item = data.get("item", {})
                if (
                    event.kind == "item/completed"
                    and item.get("type") == "userMessage"
                    and item.get("clientId") in self._injections
                ):
                    message_id = item["clientId"]
                    self._injections.discard(message_id)
                    observer = self.callbacks.injection_observer
                    if observer is not None:
                        await observer.taken(message_id)
                if event.kind == "item/started" and item.get("type") == "agentMessage":
                    self._pending = ""
                if event.kind == "item/agentMessage/delta":
                    self.turn_progress.model_responded = True
                    text = data.get("delta", "")
                    self._pending += text
                    if self.callbacks.text is not None:
                        await self.callbacks.text(text)
                if event.kind == "item/completed" and item.get("type") == "agentMessage":
                    text = item.get("text", "")
                    self._text.append(text)
                    self._pending = ""
                    if item.get("phase") in {"final_answer", None}:
                        final = text
                    await self._activity("text", "Промежуточный текст", details=text)
                if item.get("type") in {
                    "commandExecution",
                    "fileChange",
                    "mcpToolCall",
                    "dynamicToolCall",
                }:
                    self.turn_progress.model_responded = True
                    name = item.get("tool") or item.get("type", "Инструмент")
                    if event.kind == "item/started":
                        self.turn_progress.tool_started(item["id"], name)
                        guard = self.callbacks.publication_guard
                        if guard is not None:
                            guard.tool_started(item["id"], name, item.get("arguments", {}))
                        await self._activity(
                            "tool_start",
                            name,
                            tool_call_id=item["id"],
                            event_id=item["id"],
                            status="running",
                        )
                    if event.kind == "item/completed":
                        self.turn_progress.tool_finished(item["id"])
                        failed = (
                            item.get("status") in {"failed", "declined"}
                            or item.get("success") is False
                            or bool(item.get("error"))
                            or (item.get("result") or {}).get("isError", False)
                        )
                        guard = self.callbacks.publication_guard
                        if guard is not None:
                            guard.tool_finished(
                                item["id"],
                                error=failed,
                                content=[
                                    {"text": part.get("text", "")}
                                    for part in (item.get("contentItems") or [])
                                ]
                                if item.get("type") == "dynamicToolCall"
                                else (item.get("result") or {}).get("content"),
                            )
                        await self._activity(
                            "tool_finish",
                            "Инструмент завершён",
                            tool_call_id=item["id"],
                            status="failed" if failed else "success",
                        )
                if event.kind in {"item/commandExecution/outputDelta", "item/mcpToolCall/progress"}:
                    await self._activity(
                        "tool_progress",
                        "Инструмент выполняется",
                        tool_call_id=event.call_id,
                        status="running",
                    )
                if event.kind == "item/reasoning/summaryTextDelta":
                    # Отдельные дельты не сохраняем: границы могут разрезать секреты.
                    self.turn_progress.model_responded = True
                if event.kind == "item/completed" and item.get("type") == "reasoning":
                    text = "\n".join(item.get("summary") or [])
                    if text:
                        await self._activity("thinking", "Рассуждения", details=text)
                if event.kind == "error":
                    failure = codex_failure(data.get("error"))
                    provider_message = (data.get("error") or {}).get("message")
                    if data.get("willRetry"):
                        stream_retries += 1
                        await self._activity(
                            "status",
                            f"Повтор запроса Codex: {stream_retries}",
                            details=provider_message or failure.code,
                        )
                        failure = None
                        provider_message = None
                if event.kind == "thread/tokenUsage/updated":
                    responses += 1
                    usage = self._token_counter.update(data.get("tokenUsage"))
                if event.kind == "turn/completed":
                    turn = data["turn"]
                    status = turn["status"]
                    if turn.get("error"):
                        failure = codex_failure(turn["error"])
                        provider_message = turn["error"].get("message")
        finally:
            self._running = False
            if self.callbacks.usage is not None and self.session_ref is not None:
                await self.callbacks.usage(
                    TurnPayload(session_id=self.session_ref.encode(), usage=usage), route
                )
        await self.reconcile_injections(set(self._injections))
        assert self.session_ref is not None
        is_error = status != "completed"
        await self._activity(
            "turn_end", "Ход завершён", status="success" if not is_error else "failed"
        )
        payload = TurnPayload(
            session_id=self.session_ref.encode(),
            is_error=is_error,
            result=final
            if not is_error
            else "Выполнение Codex прервано"
            if status == "interrupted"
            else provider_message or "Ошибка запроса к модели",
            subtype="success" if not is_error else "error",
            duration_ms=round((time.monotonic() - started) * MILLISECONDS_PER_SECOND),
            usage=usage,
            num_turns=max(responses, 1),
            api_error_status=failure.http_status if failure else None,
            terminal_reason="aborted_tools" if status == "interrupted" else None,
        )
        return TurnResult(
            text=final if final is not None and not is_error else "\n\n".join(self._text),
            result=payload,
            assistant_error=failure.code if failure else None,
            route=route,
        )

    async def _activity(self, kind: str, summary: str, **fields: Any) -> None:
        if self.callbacks.activity is None:
            return
        try:
            async with asyncio.timeout(ACTIVITY_CALLBACK_TIMEOUT_SECONDS):
                await self.callbacks.activity(
                    {"kind": kind, "summary": summary, "event_id": str(uuid.uuid4()), **fields}
                )
        except Exception:
            pass  # Необязательная доставка активности не останавливает ход.

    async def compact(self) -> None:
        await self.runtime.compact()
        if self.callbacks.usage is not None and self.session_ref is not None:
            await self.callbacks.usage(
                TurnPayload(session_id=self.session_ref.encode()), self._route
            )

    async def abort_execution(self) -> None:
        if self.callbacks.abort is not None:
            await self.callbacks.abort()
        try:
            await asyncio.wait_for(self.runtime.interrupt(), timeout=INTERRUPT_TIMEOUT_SECONDS)
        finally:
            await self.disconnect()

    async def set_permission_mode(self, mode: str) -> None:
        self._mode = mode

    async def inject_prompt(self, text: str, message_id: str) -> None:
        if not self._running:
            raise InjectionRefusedError("no_turn")
        self._injections.add(message_id)
        try:
            async with asyncio.timeout(INJECTION_ACK_TIMEOUT_SECONDS):
                await self.runtime.steer(text, message_id)
        except InvalidRequestError as exc:
            self._injections.discard(message_id)
            raise InjectionRefusedError("no_turn") from exc
        except Exception as exc:
            raise InjectionDeliveryPendingError(
                "Доставка промпта проверяется; повторная отправка запрещена до подтверждения"
            ) from exc

    async def reconcile_injections(self, message_ids: set[str]) -> bool:
        if not message_ids:
            return True
        observer = self.callbacks.injection_observer
        if observer is None:
            return False
        # Сохраняем ID до чтения: после сбоя повторим сверку при отключении,
        # прежде чем сессия сможет перейти на другой SDK.
        self._injections.update(message_ids)
        received = await self.runtime.received_messages()
        for message_id in message_ids:
            if message_id in received:
                await observer.taken(message_id)
            else:
                await observer.returned(message_id)
            self._injections.discard(message_id)
        return True

    async def cancel_injection(self, message_id: str) -> bool:
        return False

    def partial_text(self) -> str | None:
        text = "\n\n".join([*self._text, self._pending]).strip()
        self._text, self._pending = [], ""
        return text or None

    def text_length(self) -> int:
        return len("\n\n".join([*self._text, self._pending]))
