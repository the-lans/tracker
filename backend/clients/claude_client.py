"""
Реализация общего клиента через существующий Claude Agent SDK.
"""

from __future__ import annotations

from dataclasses import fields
from typing import TYPE_CHECKING, Any

from clients.agent_client import COMPACT_COMMAND, AgentClient, ClientCallbacks
from clients.agent_timing import UserWaitClock
from clients.agent_types import AgentError, Capabilities, SessionRef, TurnPayload, TurnResult
from clients.claude_agent import ClaudeCodeSession
from services.agent_metrics import TurnProgress

if TYPE_CHECKING:
    from clients.claude_agent import ClaudeAgentClientProtocol
    from services.llm_routing import TurnRoute


def _payload(result: Any) -> TurnPayload:
    values: dict[str, Any] = {
        field.name: getattr(result, field.name, None) for field in fields(TurnPayload)
    }
    return TurnPayload(**values)


class ClaudeClient(AgentClient):
    capabilities = Capabilities(retract=True)

    @property
    def progress(self) -> TurnProgress:
        return self.session.turn_progress

    def set_wait_clock(self, clock: UserWaitClock) -> None:
        self.session.user_wait_clock = clock

    def __init__(self, client: ClaudeAgentClientProtocol, callbacks: ClientCallbacks) -> None:
        self.sdk = client
        self.callbacks = callbacks
        self._route: TurnRoute | None = None
        self.session = ClaudeCodeSession(
            client,
            on_text_delta=callbacks.text,
            on_activity=callbacks.activity,
            on_abort=callbacks.abort,
            on_rate_limit=callbacks.rate_limit,
            injection_observer=callbacks.injection_observer,
            publication_guard=callbacks.publication_guard,
        )

    @property
    def session_ref(self) -> SessionRef | None:
        native_id = self.session.session_id
        return SessionRef("claude", native_id) if native_id else None

    async def connect(self) -> None:
        await self.session.connect()

    async def disconnect(self) -> None:
        await self.session.disconnect()

    async def run(self, prompt: str, *, route: TurnRoute | None = None) -> TurnResult:
        self._route = route
        result = await self.session.send_and_collect_text(prompt)
        payload = _payload(result.result)
        if self.callbacks.usage is not None:
            await self.callbacks.usage(payload, route)
        return TurnResult(result.text, payload, result.assistant_error, route)

    async def compact(self) -> None:
        result = await self.session.send_and_collect_text(COMPACT_COMMAND)
        if self.callbacks.usage is not None:
            payload = _payload(result.result)
            await self.callbacks.usage(payload, self._route)
        if result.is_error:
            raise AgentError("Не удалось сжать историю Claude")

    async def abort_execution(self) -> None:
        await self.session.abort_turn()

    async def set_permission_mode(self, mode: str) -> None:
        await self.session.set_permission_mode(mode)  # type: ignore[arg-type]

    async def inject_prompt(self, text: str, message_id: str) -> None:
        await self.session.inject_prompt(text, message_id)

    async def cancel_injection(self, message_id: str) -> bool:
        return await self.session.cancel_injection(message_id)

    def partial_text(self) -> str | None:
        return self.session.take_partial_turn_text()

    def text_length(self) -> int:
        return self.session.turn_text_length()
