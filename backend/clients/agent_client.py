"""
Базовый класс исполнителя: вызывающий код не зависит от SDK.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from clients.agent_timing import UserWaitClock
from clients.agent_types import ActivityHandler, Capabilities, SessionRef, TurnPayload, TurnResult
from services.agent_metrics import TurnProgress

if TYPE_CHECKING:
    from claude_agent_sdk import RateLimitInfo

    from clients.claude_agent import InjectionObserver, PublicationGuard
    from services.llm_routing import TurnRoute


COMPACT_COMMAND = "/compact"


@dataclass(kw_only=True)
class ClientCallbacks:
    usage: Callable[[TurnPayload, TurnRoute | None], Awaitable[None]] | None = None
    text: Callable[[str], Awaitable[None]] | None = None
    activity: ActivityHandler | None = None
    abort: Callable[[], Awaitable[None]] | None = None
    rate_limit: Callable[[RateLimitInfo], Awaitable[None]] | None = None
    injection_observer: InjectionObserver | None = None
    publication_guard: PublicationGuard | None = None


class AgentClient(ABC):
    """
    Одна native-сессия. Mutex и выбор исполнителя принадлежат AgentSession.
    """

    capabilities = Capabilities()

    @property
    @abstractmethod
    def progress(self) -> TurnProgress: ...

    @abstractmethod
    def set_wait_clock(self, clock: UserWaitClock) -> None: ...

    @property
    @abstractmethod
    def session_ref(self) -> SessionRef | None: ...

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def disconnect(self) -> None: ...

    @abstractmethod
    async def run(self, prompt: str, *, route: TurnRoute | None = None) -> TurnResult: ...

    @abstractmethod
    async def compact(self) -> None: ...

    @abstractmethod
    async def abort_execution(self) -> None: ...

    @abstractmethod
    async def set_permission_mode(self, mode: str) -> None: ...

    @abstractmethod
    async def inject_prompt(self, text: str, message_id: str) -> None: ...

    async def reconcile_injections(self, message_ids: set[str]) -> bool:
        return False

    @abstractmethod
    async def cancel_injection(self, message_id: str) -> bool: ...

    @abstractmethod
    def partial_text(self) -> str | None: ...

    @abstractmethod
    def text_length(self) -> int: ...
