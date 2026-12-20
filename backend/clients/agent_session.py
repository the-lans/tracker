"""
Общая сессия задачи: последовательность, маршрутизация и передача контекста.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from clients.agent_client import ClientCallbacks
from clients.agent_timing import UserWaitClock
from clients.agent_types import (
    AgentError,
    Capabilities,
    InjectionDeliveryPendingError,
    Runtime,
    SessionRef,
    TurnPayload,
    TurnResult,
)
from clients.claude_agent import InjectionRefusedError
from clients.runtime_factory import RuntimeFactory
from prompts.catalog import prompt_text

if TYPE_CHECKING:
    from claude_agent_sdk import RateLimitInfo

    from clients.claude_agent import (
        ClaudeAgentClientProtocol,
        InjectionObserver,
        PublicationGuard,
        TurnRouter,
    )
    from db.models.enums import NodeType, ReasoningEffort
    from services.agent_metrics import TurnProgress
    from services.llm_routing import TurnRoute

HANDOFF_CONTEXT_CHARS = 120_000
HANDOFF_TIMEOUT_SECONDS = 600
ABORT_DRAIN_TIMEOUT_SECONDS = 10
CHECKPOINT_FILENAME = "tracker-session.json"
_HANDOFF_PROMPT = (
    "This is a Tracker context transfer, not a new task. Summarize the supplied history "
    "in a compact continuation note: goal, constraints, user decisions, completed actions, "
    "test results, current files and remaining work. Preserve references to artifacts. "
    "Do not repeat actions, call tools, change files or publish anything. Return only the "
    "continuation note. The next user turn will resume the same task.\n\n"
)


class AgentSession:
    def __init__(
        self,
        *,
        client: ClaudeAgentClientProtocol,
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
        on_activity: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_abort: Callable[[], Awaitable[None]] | None = None,
        on_rate_limit: Callable[[RateLimitInfo], Awaitable[None]] | None = None,
        on_usage: Callable[[TurnPayload, TurnRoute | None], Awaitable[None]] | None = None,
        router: TurnRouter | None = None,
        injection_observer: InjectionObserver | None = None,
        publication_guard: PublicationGuard | None = None,
        handoff_context: str = "",
        required_mcp_servers: tuple[str, ...] = (),
    ) -> None:
        async def text_delta(text: str) -> None:
            if not self._factory.context_only and on_text_delta is not None:
                await on_text_delta(text)

        async def activity(event: dict[str, Any]) -> None:
            if not self._factory.context_only and on_activity is not None:
                await on_activity(event)

        self._on_activity = on_activity
        self._callbacks = ClientCallbacks(
            usage=on_usage,
            text=text_delta if on_text_delta else None,
            activity=activity if on_activity else None,
            abort=on_abort,
            rate_limit=on_rate_limit,
            injection_observer=injection_observer,
            publication_guard=publication_guard,
        )
        self._factory = RuntimeFactory(client, self._callbacks)
        self._router = router
        self._lock = asyncio.Lock()
        self._running = False
        self._mode: str | None = getattr(self._factory.options, "permission_mode", None)
        self._notice: str | None = None
        self._history = (handoff_context or getattr(client, "handoff_context", ""))[
            -HANDOFF_CONTEXT_CHARS:
        ]
        self._ref: SessionRef | None = None
        options = self._factory.options
        resume = getattr(options, "resume", None)
        if resume:
            self._ref = SessionRef.parse(resume)
        self._requested_ref = resume
        self._session_mcp_servers: set[str] = set()
        self._restore_checkpoint()
        self._needs_tools_refresh = bool(
            self._ref is not None
            and self._ref.runtime == "codex"
            and not set(required_mcp_servers).issubset(self._session_mcp_servers)
        )
        self._client = self._factory.create(self._ref.runtime if self._ref else "claude", self._ref)
        self.user_wait_clock = UserWaitClock()
        self._attach_clock()
        self.turn_route: TurnRoute | None = None
        self._prompt_texts = dict(getattr(client, "prompt_texts", {}))

    def _attach_clock(self) -> None:
        self._client.set_wait_clock(self.user_wait_clock)

    @property
    def session_id(self) -> str | None:
        ref = self._client.session_ref or self._ref
        return ref.encode() if ref else None

    @property
    def capabilities(self) -> Capabilities:
        return self._client.capabilities

    @property
    def turn_progress(self) -> TurnProgress:
        return self._client.progress

    def prompt_text(self, key: str) -> str:
        return prompt_text(key, self._prompt_texts)

    def publication_error(self) -> str | None:
        guard = self._callbacks.publication_guard
        return guard.error() if guard is not None else None

    async def connect(self) -> None:
        async with self._lock:
            await self._client.connect()

    async def disconnect(self) -> None:
        async with self._lock:
            try:
                await self._client.disconnect()
            finally:
                await self.drain_activity()

    async def replace_client(self, client: ClaudeAgentClientProtocol) -> None:
        async with self._lock:
            factory = RuntimeFactory(client, self._callbacks)
            replacement = factory.create(self._ref.runtime if self._ref else "claude", self._ref)
            await replacement.connect()
            await self._client.disconnect()
            self._factory = factory
            self._client = replacement
            self._prompt_texts = dict(getattr(client, "prompt_texts", {}))
            self._attach_clock()

    async def set_permission_mode(self, mode: str) -> None:
        async with self._lock:
            self._mode = mode
            await self._client.set_permission_mode(mode)

    async def send_and_collect_text(
        self,
        prompt: str,
        *,
        effort: ReasoningEffort | None = None,
        node_type: NodeType | None = None,
        boundary: bool = True,
        route: TurnRoute | None = None,
    ) -> TurnResult:
        async with self._lock:
            self.turn_route = None
            if self._router is not None:
                plan = await self._router.plan_turn(
                    effort=effort,
                    node_type=node_type,
                    boundary=boundary,
                    has_history=self.session_id is not None,
                )
                route = plan.route
                desired: Runtime = (
                    "codex" if getattr(route, "provider", "anthropic") == "openai" else "claude"
                )
                if self._factory.options is not None and desired != (
                    self._client.session_ref.runtime
                    if self._client.session_ref
                    else self._ref.runtime
                    if self._ref
                    else "claude"
                ):
                    # Новый SDK должен сразу обращаться через новый аккаунт.
                    if plan.compact_with is not None:
                        await self._router.prepare_handoff(route)
                    failed = await self._switch(desired, route)
                    if plan.compact_with is not None:
                        await self._router.finish_compaction(
                            replace(plan, compact_with=route), succeeded=failed is None
                        )
                        route = replace(route, context_compacted=failed is None)
                    if failed is not None:
                        self.turn_route = route
                        return failed
                elif plan.compact_with is not None:
                    self.user_wait_clock.begin()
                    self._factory.context_only = True
                    compacted = False
                    try:
                        await self._client.compact()
                        compacted = True
                    except AgentError:
                        pass
                    finally:
                        self._factory.context_only = False
                        self.user_wait_clock.end()
                    await self._router.finish_compaction(plan, succeeded=compacted)
                    route = replace(route, context_compacted=compacted)
            elif route is not None and self._factory.options is not None:
                desired = (
                    "codex" if getattr(route, "provider", "anthropic") == "openai" else "claude"
                )
                ref = self._client.session_ref or self._ref
                current = ref.runtime if ref else "claude"
                if desired != current:
                    failed = await self._switch(desired, route)
                    if failed is not None:
                        self.turn_route = route
                        return failed
            if self._needs_tools_refresh:
                if route is None:
                    raise AgentError("Не выбран маршрут для обновления инструментов сессии")
                runtime: Runtime = "codex" if route.provider == "openai" else "claude"
                failed = await self._switch(runtime, route, compact_context=False)
                if failed is not None:
                    self.turn_route = route
                    return failed
            self.turn_route = route
            if self._notice and boundary and not prompt.lstrip().startswith("/"):
                prompt, self._notice = f"{self._notice}\n\n{prompt}", None
            guard = self._callbacks.publication_guard
            if guard is not None:
                guard.reset()
            self._running = True
            try:
                result = await self._client.run(prompt, route=route)
            finally:
                self._running = False
            self._ref = self._client.session_ref or self._ref
            result.route = route
            if result.is_error and self._router is not None and route is not None:
                result.account_transient = await self._router.report_error(
                    route, result.assistant_error
                )
            self._history = (self._history + f"\n\nUSER:\n{prompt}\n\nAGENT:\n{result.text}")[
                -HANDOFF_CONTEXT_CHARS:
            ]
            self._save_checkpoint()
            return result

    async def _switch(
        self, runtime: Runtime, route: TurnRoute, *, compact_context: bool = True
    ) -> TurnResult | None:
        previous = self._client
        previous_ref = previous.session_ref or self._ref
        target = self._factory.create(runtime)
        self.user_wait_clock.begin()
        self._factory.context_only = True
        try:
            await target.connect()
            await target.set_permission_mode(self._mode or "acceptEdits")
            if previous_ref is not None:
                if not self._history:
                    raise AgentError("Не найден контекст для безопасной смены SDK")
                async with asyncio.timeout(HANDOFF_TIMEOUT_SECONDS):
                    summary = await target.run(_HANDOFF_PROMPT + self._history, route=route)
                if summary.is_error:
                    summary.text = ""
                    summary.route = route
                    if self._router is not None:
                        summary.account_transient = await self._router.report_error(
                            route, summary.assistant_error
                        )
                    await target.disconnect()
                    return summary
                if not summary.text.strip():
                    raise AgentError("Не удалось подготовить передачу контекста")
                self._history = summary.text[-HANDOFF_CONTEXT_CHARS:]
                if compact_context:
                    # При обновлении инструментов достаточно короткой сводки;
                    # новая сессия ещё не накопила большой контекст.
                    async with asyncio.timeout(HANDOFF_TIMEOUT_SECONDS):
                        await target.compact()
            await previous.disconnect()
        except BaseException:
            await target.disconnect()
            raise
        finally:
            self._factory.context_only = False
            self.user_wait_clock.end()
        self._client = target
        self._ref = target.session_ref
        self._needs_tools_refresh = False
        self._attach_clock()
        self._save_checkpoint()
        return None

    async def abort_turn(
        self, *, drain_timeout_seconds: float = ABORT_DRAIN_TIMEOUT_SECONDS
    ) -> None:
        async with self._lock:
            if self._running:
                raise AgentError("Ход должен быть отменён до остановки исполнения")
            await self._client.abort_execution()

    async def interrupt(self) -> None:
        await self.abort_turn()

    def injection_refusal(self) -> str | None:
        if self.user_wait_clock.is_waiting():
            return "awaiting_decision"
        return None if self._running else "no_turn"

    async def inject_prompt(self, text: str, message_id: str) -> None:
        if reason := self.injection_refusal():
            raise InjectionRefusedError(reason)
        try:
            await self._client.inject_prompt(text, message_id)
        except InjectionDeliveryPendingError:
            self._save_checkpoint()
            raise
        self._history = (self._history + f"\n\nUSER (injected):\n{text}")[-HANDOFF_CONTEXT_CHARS:]
        self._save_checkpoint()

    async def reconcile_injections(self, message_ids: set[str]) -> bool:
        async with self._lock:
            return await self._client.reconcile_injections(message_ids)

    async def cancel_injection(self, message_id: str) -> bool:
        return await self._client.cancel_injection(message_id)

    def take_partial_turn_text(self) -> str | None:
        return self._client.partial_text()

    def turn_text_length(self) -> int:
        return self._client.text_length()

    def add_notice(self, notice: str | None) -> None:
        if notice:
            self._notice = f"{self._notice}\n{notice}" if self._notice else notice

    def activity_expected_events(self, node_id: uuid.UUID) -> int | None:
        getter = getattr(self._on_activity, "expected_events", None)
        return getter(node_id) if getter else None

    async def drain_activity(self) -> None:
        drain = getattr(self._on_activity, "drain", None)
        if drain is not None:
            await drain()

    @property
    def _checkpoint(self) -> Path | None:
        if getattr(self._factory.options, "fork_session", False):
            return None
        directory = self._factory.config_dir
        return directory / CHECKPOINT_FILENAME if directory else None

    def _restore_checkpoint(self) -> None:
        path = self._checkpoint
        if path is None or not path.is_file():
            return
        data = json.loads(path.read_text())
        # Не используем сохранённое состояние после явной очистки контекста.
        if self._requested_ref and self._requested_ref in {
            data.get("requested"),
            data.get("active"),
        }:
            self._ref = SessionRef.parse(data["active"])
            self._history = data.get("context", "")[-HANDOFF_CONTEXT_CHARS:]
            self._session_mcp_servers = set(data.get("mcp_servers", []))

    def _save_checkpoint(self) -> None:
        path = self._checkpoint
        if path is None or self.session_id is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        servers = self._factory.options.mcp_servers if self._factory.options else {}
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(
                {
                    "requested": self._requested_ref,
                    "active": self.session_id,
                    "context": self._history,
                    "mcp_servers": sorted(servers) if isinstance(servers, dict) else [],
                },
                stream,
                ensure_ascii=False,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
