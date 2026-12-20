"""
Контракт исполнения Tracker, независимый от SDK поставщика.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from services.llm_routing import TurnRoute

Runtime = Literal["claude", "codex"]
ActivityHandler = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class SessionRef:
    runtime: Runtime
    native_id: str

    @classmethod
    def parse(cls, value: str) -> SessionRef:
        # Исторические UUID без префикса всегда принадлежат Claude Code.
        if value.startswith("codex:"):
            native_id = value.removeprefix("codex:")
            if not native_id:
                raise ValueError("Пустой идентификатор сессии Codex")
            return cls("codex", native_id)
        if not value:
            raise ValueError("Пустой идентификатор сессии")
        return cls("claude", value)

    def encode(self) -> str:
        return f"codex:{self.native_id}" if self.runtime == "codex" else self.native_id


@dataclass(frozen=True, slots=True)
class Capabilities:
    steer: bool = True
    retract: bool = False
    fork: bool = True


@dataclass(slots=True)
class AgentFailure:
    code: str
    retryable: bool
    scope: Literal["account", "network", "runtime", "policy"]
    http_status: int | None = None


class AgentError(RuntimeError):
    """
    Сбой исполнителя без сырого SDK payload или credentials в сообщении.
    """

    def __init__(self, message: str, *, failure: AgentFailure | None = None) -> None:
        super().__init__(message)
        self.failure = failure or AgentFailure("runtime_error", True, "runtime")


class InjectionDeliveryPendingError(RuntimeError):
    """
    Запрос мог быть принят CLI; до сверки истории повтор запрещён.
    """


@dataclass(slots=True, kw_only=True)
class TurnPayload:
    """
    Итог хода; поля сохраняют контракт существующих потребителей Tracker.
    """

    session_id: str
    is_error: bool = False
    result: str | None = None
    subtype: str = "success"
    duration_ms: int = 0
    duration_api_ms: int = 0
    num_turns: int = 1
    usage: dict[str, Any] | None = None
    model_usage: dict[str, Any] | None = None
    total_cost_usd: float | None = None
    terminal_reason: str | None = None
    api_error_status: int | None = None
    errors: list[str] | None = None
    structured_output: Any = None


@dataclass(slots=True)
class TurnResult:
    text: str
    result: TurnPayload
    assistant_error: str | None = None
    route: TurnRoute | None = None
    account_transient: bool | None = None

    @property
    def session_id(self) -> str:
        return self.result.session_id

    @property
    def is_error(self) -> bool:
        return self.result.is_error


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentEvent:
    kind: str
    turn_id: str
    event_id: str
    call_id: str | None = None
    parent_call_id: str | None = None
    phase: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


class TurnHandle(Protocol):
    def events(self) -> AsyncIterator[AgentEvent]: ...
    async def interrupt(self) -> None: ...
    async def steer(self, text: str, message_id: str) -> None: ...


def failure_from_status(status: int | None) -> AgentFailure:
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return AgentFailure("authentication_failed", False, "account", status)
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return AgentFailure("rate_limit", True, "account", status)
    if status in (HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND, HTTPStatus.UNPROCESSABLE_ENTITY):
        return AgentFailure("invalid_request", False, "runtime", status)
    return AgentFailure("server_error", True, "network", status)
