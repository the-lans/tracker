"""
Обёртка над Claude Agent SDK для одной сессии задачи (раздел 6 ТЗ).

Модель владения (план реализации, "Архитектурные решения", п. A): один
экземпляр `ClaudeCodeSession` живёт в памяти РОВНО ОДНОГО долгоживущего
Celery-таска на весь активный жизненный цикл сессии задачи — не
пересоздаётся между нодами пайплайна, запусками библиотечных промтов или
свободными промтами. Внутренний `asyncio.Lock` — структурная реализация
раздела 6.2 ("любое обращение к сессии... обязано проходить через единый
внутрипроцессный семафор (mutex) на уровне Celery-задачи"): пока сессию
обслуживает один таск, лок не даёт даже случайно вызвать два метода
параллельно из одной корутины.

`ClaudeCodeSession` принимает уже сконструированный клиент через параметр
конструктора (не создаёт `ClaudeSDKClient` сам) — это даёт тестам
подставлять фейковый клиент, реализующий тот же протокол, без реального
подпроцесса `claude` и без аутентификации.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    CLIConnectionError,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from app_logging.config import get_logger
from prompts.catalog import PromptTexts, prompt_text
from services import agent_metrics
from services.activity_status import activity_status
from services.failure_classification import normalize_assistant_error
from services.twg import TWG_PLUGIN_PATH, twg_enabled

if TYPE_CHECKING:
    from claude_agent_sdk.types import CanUseTool, McpServerConfig, Message
    from claude_agent_sdk.types import PermissionMode as SdkPermissionMode

    from db.models.enums import NodeType, ReasoningEffort
    from services.llm_routing import TurnPlan, TurnRoute

logger = get_logger("claude_agent")

REMOTE_CONTROL_EXTRA_ARG = "remote-control"
REPLAY_USER_MESSAGES_EXTRA_ARG = "replay-user-messages"
# Правило 1 CLAUDE.md: ход сессии начинает только запрос трекера. Фоновая
# команда или запланированное пробуждение агента завершаются ходом без
# запроса, и его ответ достался бы следующему запросу трекера.
SEQUENTIAL_TURNS_ENV = {
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_DISABLE_CRON": "1",
}
# Раздел 19.3: коммиты и PR агента — без трейлеров и подписи Claude Code.
# Передаётся флагом `--settings`: он приоритетнее `.claude/settings.json`
# репозитория задачи, и репозиторий не может вернуть подпись.
SESSION_CLI_SETTINGS = json.dumps(
    {"attribution": {"commit": "", "pr": "", "sessionUrl": False}},
)
_CONTENT_BLOCK_START_EVENT = "content_block_start"
_CONTENT_BLOCK_DELTA_EVENT = "content_block_delta"
_TEXT_DELTA = "text_delta"
_TEXT_BLOCK = "text"
# Текстовые блоки хода — отдельные реплики агента (до и после вызова
# инструмента): в ответе они идут абзацами, а не сливаются в одну строку.
TEXT_BLOCK_SEPARATOR = "\n\n"
# Раздел 19.7, «Сжатие контекста»: слэш-команда CLI, уходит буквально (правило 2).
COMPACT_COMMAND = "/compact"
# Сжатие не входит в таймаут ноды, но и не длится бесконечно: зависшее
# прерывается, и ход идёт на новом аккаунте без него.
COMPACT_TIMEOUT_SECONDS = 600.0
# Управляющий запрос CLI: снять ещё не взятое сообщение с его очереди (раздел 7.3).
CANCEL_ASYNC_MESSAGE_SUBTYPE = "cancel_async_message"
# Меньше ожидания ответа API (`prompt_injection.REPLY_WAIT_SECONDS`): иначе отмена,
# которую воркер ещё выполняет, выглядела бы для пользователя ошибкой.
_CANCEL_INJECTION_TIMEOUT_SECONDS = 4.0
# Влитое сообщение, не взятое до конца хода и уже начатое CLI отдельным ходом:
# сколько ждать его начала и каждого следующего события при вычитке (раздел 7.3).
_FOLLOWUP_FIRST_EVENT_SECONDS = 3.0
_FOLLOWUP_EVENT_SECONDS = 120.0

# Получатель фрагментов ответа по мере генерации (раздел 15.2).
TextDeltaHandler = Callable[[str], Awaitable[None]]
# Получатель изменений лимита LLM-аккаунта, о которых сообщает CLI (раздел 16.2).
RateLimitHandler = Callable[[RateLimitInfo], Awaitable[None]]
# Вызывается при прерывании хода до `interrupt()` — чтобы снять то, что ход
# успел начать вне самой сессии (ожидание решения пользователя).
AbortHandler = Callable[[], Awaitable[None]]


class ClaudeAgentClientProtocol(Protocol):
    """Часть интерфейса `ClaudeSDKClient`, которой пользуется `ClaudeCodeSession`."""

    def connect(self) -> Awaitable[None]: ...
    def disconnect(self) -> Awaitable[None]: ...
    def query(self, prompt: str) -> Awaitable[None]: ...
    def receive_response(self) -> AsyncIterator[Message]: ...
    def interrupt(self) -> Awaitable[None]: ...
    def set_permission_mode(self, mode: SdkPermissionMode) -> Awaitable[None]: ...
    def inject_message(self, text: str, message_id: str) -> Awaitable[None]: ...
    def cancel_injected_message(self, message_id: str) -> Awaitable[bool]: ...


class InjectionObserver(Protocol):
    """
    Судьба сообщения, влитого в идущий ход (раздел 7.3): агент его взял
    (`taken`) либо оно возвращено до того, как агент его увидел (`returned`).
    """

    async def taken(self, message_id: str) -> None: ...

    async def returned(self, message_id: str) -> None: ...


class InjectionRefusedError(RuntimeError):
    """Влить сообщение сейчас нельзя; ``reason`` — машинная причина для API."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TurnRouter(Protocol):
    """
    Аккаунт хода (раздел 19.7, `services/account_router.py`): маршрут
    выбирается перед каждым ходом, ошибка хода сообщается аккаунту маршрута.
    """

    async def plan_turn(
        self,
        *,
        effort: ReasoningEffort | None,
        node_type: NodeType | None,
        boundary: bool,
        has_history: bool,
    ) -> TurnPlan: ...

    async def finish_compaction(self, plan: TurnPlan, *, succeeded: bool) -> None: ...

    async def report_error(self, route: TurnRoute, assistant_error: str | None) -> bool | None: ...


class LlmAccountMissingError(RuntimeError):
    """Задаче без LLM-аккаунта понадобилась сессия Claude Code (раздел 3.1)."""


class OfflineAgentClient:
    """
    Сессия задачи без LLM-аккаунта (раздел 3.1, решение №19 плана): пайплайн
    из одних скриптов работает, не запуская Claude Code CLI. Обращение к LLM
    сюда не доходит — его отклоняют проверки до запуска
    (`services/task_launch.py`) и постановки ручного запроса; если всё же
    дошло, ход завершается понятной ошибкой.
    """

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def query(self, prompt: str) -> None:  # noqa: ARG002 — интерфейс ClaudeSDKClient
        message = "У задачи нет LLM-аккаунта — выполнять LLM-ноды и промты нечем"
        raise LlmAccountMissingError(message)

    async def receive_response(self) -> AsyncIterator[Message]:
        return
        yield  # pragma: no cover — делает метод асинхронным генератором

    async def interrupt(self) -> None:
        return None

    async def set_permission_mode(self, mode: SdkPermissionMode) -> None:  # noqa: ARG002
        return None

    async def inject_message(self, text: str, message_id: str) -> None:  # noqa: ARG002
        message = "У задачи нет LLM-аккаунта — влить сообщение некуда"
        raise LlmAccountMissingError(message)

    async def cancel_injected_message(self, message_id: str) -> bool:  # noqa: ARG002
        return False


class TrackerSdkClient(ClaudeSDKClient):
    """
    `ClaudeSDKClient` с влитием сообщения посреди хода и его отменой (раздел 7.3).

    Сообщение с `uuid`, отправленное во время хода, CLI ставит в свою очередь и
    показывает модели на ближайшей границе инструмента — в том же ходе, с одним
    общим `ResultMessage`. Пока агент его не взял, CLI умеет его забрать:
    управляющий запрос `cancel_async_message` (в обёртке SDK его нет, поэтому
    вызывается через внутренний канал управляющих запросов; наличие проверяет
    `tests/test_claude_agent.py`).
    """

    def __init__(
        self, *, options: ClaudeAgentOptions, prompt_texts: PromptTexts | None = None
    ) -> None:
        super().__init__(options=options)
        self.prompt_texts = dict(prompt_texts or {})

    async def inject_message(self, text: str, message_id: str) -> None:
        async def one_message() -> AsyncIterator[dict[str, object]]:
            yield {
                "type": "user",
                "message": {"role": "user", "content": text},
                "parent_tool_use_id": None,
                "uuid": message_id,
            }

        await self.query(one_message())

    async def cancel_injected_message(self, message_id: str) -> bool:
        """`True` — сообщение снято с очереди CLI; `False` — агент его уже взял."""
        control = getattr(self, "_query", None)
        if control is None:
            message = "Not connected. Call connect() first."
            raise CLIConnectionError(message)
        response = await control._send_control_request(  # noqa: SLF001
            {"subtype": CANCEL_ASYNC_MESSAGE_SUBTYPE, "message_uuid": message_id},
            timeout=_CANCEL_INJECTION_TIMEOUT_SECONDS,
        )
        return bool(response.get("cancelled"))


def build_claude_agent_options(
    *,
    resume_session_id: str | None,
    cwd: str,
    permission_mode: str | None,
    mcp_servers: dict[str, McpServerConfig],
    claude_config_dir: str,
    enable_remote_control: bool,
    can_use_tool: CanUseTool | None = None,
    fork_session: bool = False,
    add_dirs: Sequence[str] = (),
    cli_path: str | None = None,
    cli_env: Mapping[str, str] | None = None,
    prompt_texts: PromptTexts | None = None,
    additional_system_prompt: str | None = None,
) -> ClaudeAgentOptions:
    """
    Собирает `ClaudeAgentOptions` для сессии задачи (раздел 6.1, 19.5).

    ``enable_remote_control`` обязан быть `True` ТОЛЬКО при первом
    `connect()` задачи (раздел 6.1/6.3, решение №1 плана реализации) —
    после установления моста повторная передача флага при resume не
    требуется. ``claude_config_dir`` — конфигурационная директория сессии
    задачи (раздел 6.4): входов в ней нет, к модели CLI обращается через
    `llm-gateway` с токеном сессии из ``cli_env`` (раздел 19.7).

    Частичные сообщения включены всегда: ответ показывается в ленте по мере
    генерации (раздел 15.2). ``fork_session`` вместе с ``resume_session_id``
    продолжает чужую историю в новой сессии, не меняя исходную, — так
    пересказывается история родительской задачи. ``add_dirs`` — каталоги вне
    ``cwd``, с которыми сессии можно работать: артефакты задачи (раздел 14.3).
    ``additional_system_prompt`` добавляет инструкции конкретного вида сессии
    к общему системному пресету, сохраняя инструкции подключённых инструментов.
    ``cli_path`` и ``cli_env`` — обёртка, запускающая CLI в контейнере сессии,
    и её настройки (раздел 19.3, `services/session_container.py`). Фоновые
    задачи и пробуждения CLI выключены всегда (`SEQUENTIAL_TURNS_ENV`), подпись
    Claude Code в коммитах и PR — тоже (`SESSION_CLI_SETTINGS`).
    """
    extra_args: dict[str, str | None] = {}
    extra_args[REPLAY_USER_MESSAGES_EXTRA_ARG] = None
    if enable_remote_control:
        extra_args[REMOTE_CONTROL_EXTRA_ARG] = None

    logger.info(
        "claude_agent_options_built",
        resume_session_id=resume_session_id,
        cwd=cwd,
        permission_mode=permission_mode,
        mcp_server_names=sorted(mcp_servers),
        enable_remote_control=enable_remote_control,
        extra_args=extra_args,
        fork_session=fork_session,
        add_dirs=list(add_dirs),
        cli_path=cli_path,
    )

    load_twg = cli_path is not None and twg_enabled()
    diagnostics = agent_metrics.diagnostics_enabled()
    system_parts = [
        prompt_text(key, prompt_texts)
        for key, enabled in (
            ("system.knowledge", "tracker-knowledge" in mcp_servers),
            ("system.twg", load_twg),
            ("system.git", "tracker-git" in mcp_servers),
            ("system.tests", "tracker-tests" in mcp_servers),
        )
        if enabled
    ]
    if additional_system_prompt:
        system_parts.append(additional_system_prompt)
    return ClaudeAgentOptions(
        resume=resume_session_id,
        fork_session=fork_session,
        cwd=cwd,
        permission_mode=permission_mode,  # type: ignore[arg-type]
        mcp_servers=mcp_servers,
        system_prompt={
            "type": "preset",
            "preset": "claude_code",
            "append": "\n".join(system_parts),
        }
        if system_parts
        else None,
        env={
            **(cli_env or {}),
            **SEQUENTIAL_TURNS_ENV,
            "CLAUDE_CONFIG_DIR": claude_config_dir,
        },
        cli_path=cli_path,
        extra_args=extra_args,
        can_use_tool=can_use_tool,
        include_partial_messages=True,
        add_dirs=list(add_dirs),
        settings=SESSION_CLI_SETTINGS,
        max_turns=agent_metrics.diagnostics_max_turns() if diagnostics else None,
        disallowed_tools=agent_metrics.DIAGNOSTIC_DISALLOWED_TOOLS if diagnostics else [],
        stderr=agent_metrics.log_cli_stderr if diagnostics else None,
        plugins=[{"type": "local", "path": TWG_PLUGIN_PATH}] if load_twg else [],
    )


def _join_text_blocks(parts: list[str]) -> str:
    return TEXT_BLOCK_SEPARATOR.join(part for part in parts if part)


def _own_text_blocks(message: AssistantMessage) -> list[str]:
    """
    Текст ответа самого агента: реплики субагентов не входят ни в поток, ни в
    итог хода — иначе место решения в потоке и в ответе разошлось бы (15.2).
    """
    if message.parent_tool_use_id is not None:
        return []
    return [block.text for block in message.content if isinstance(block, TextBlock)]


def _starts_text_block(message: StreamEvent) -> bool:
    """Начало нового текстового блока в ответе самого агента."""
    if message.parent_tool_use_id is not None:
        return False
    event = message.event
    block = event.get("content_block") or {}
    return event.get("type") == _CONTENT_BLOCK_START_EVENT and block.get("type") == _TEXT_BLOCK


def _text_delta_of(message: StreamEvent) -> str | None:
    """Фрагмент текста ответа самого агента; события субагентов не показываются."""
    if message.parent_tool_use_id is not None:
        return None
    event = message.event
    if event.get("type") != _CONTENT_BLOCK_DELTA_EVENT:
        return None
    delta = event.get("delta") or {}
    if delta.get("type") != _TEXT_DELTA:
        return None
    text = delta.get("text")
    return text if isinstance(text, str) and text else None


class SessionTurnResult:
    """
    Результат одного обращения к сессии — текст ответа плюс сырой `ResultMessage`.

    Классификация "временный сбой vs постоянный" (раздел 17.3) — решение
    вызывающего кода (`services/failure_classification.py`), а не этого
    клиента: здесь только добросовестно передаётся то, что вернул SDK, —
    в том числе тип ошибки последнего `AssistantMessage` хода.
    """

    __slots__ = ("account_transient", "assistant_error", "result", "route", "text")

    def __init__(
        self,
        *,
        text: str,
        result: ResultMessage,
        assistant_error: str | None = None,
        route: TurnRoute | None = None,
        account_transient: bool | None = None,
    ) -> None:
        self.text = text
        self.result = result
        self.assistant_error = assistant_error
        # Каким аккаунтом выполнен ход и временна ли его ошибка с учётом других
        # аккаунтов автора (раздел 17.3); None — ошибка не про аккаунт.
        self.route = route
        self.account_transient = account_transient

    @property
    def is_error(self) -> bool:
        return self.result.is_error

    @property
    def session_id(self) -> str:
        return self.result.session_id


_ABORT_DRAIN_TIMEOUT_SECONDS = 10.0
_ACTIVITY_CALLBACK_TIMEOUT_SECONDS = 0.01


class PublicationGuard(Protocol):
    """
    Подтверждённые отказы публикации текущего хода, независимо от текста модели.
    """

    def reset(self) -> None: ...

    def error(self) -> str | None: ...

    def tool_started(self, call_id: str, name: str, args: dict[str, Any]) -> None: ...

    def tool_finished(self, call_id: str, *, error: bool, content: Any) -> None: ...


class UserWaitClock:
    """
    Раздел 7.3: таймаут ноды ограничивает ожидание ответа LLM, а не решения
    пользователя — время, пока ход ждёт ответа в виджете выбора (9.6), в него
    не входит. Не входит и служебный ход сжатия контекста (раздел 19.7): у
    него свой предел `COMPACT_TIMEOUT_SECONDS`.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._waited = 0.0
        self._started: float | None = None

    def begin(self) -> None:
        if self._started is None:
            self._started = self._now()

    def end(self) -> None:
        if self._started is not None:
            self._waited += self._now() - self._started
            self._started = None

    def is_waiting(self) -> bool:
        return self._started is not None

    def waited_seconds(self) -> float:
        """Сколько всего ход ждал пользователя, включая идущее сейчас ожидание."""
        current = self._now() - self._started if self._started is not None else 0.0
        return self._waited + current


class ClaudeCodeSession:
    """Владелец единственного клиента активной сессии задачи (раздел 6.1, 6.2)."""

    def __init__(
        self,
        client: ClaudeAgentClientProtocol,
        *,
        on_text_delta: TextDeltaHandler | None = None,
        on_activity: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_abort: AbortHandler | None = None,
        on_rate_limit: RateLimitHandler | None = None,
        router: TurnRouter | None = None,
        injection_observer: InjectionObserver | None = None,
        publication_guard: PublicationGuard | None = None,
    ) -> None:
        self._client = client
        self._prompt_texts: PromptTexts = dict(getattr(client, "prompt_texts", {}))
        self._on_text_delta = on_text_delta
        self._on_activity = on_activity
        self._activity_tasks: dict[str, str] = {}
        self._on_abort = on_abort
        self._on_rate_limit = on_rate_limit
        self._router = router
        self._injection_observer = injection_observer
        self._publication_guard = publication_guard
        # Влитые в идущий ход сообщения: `message_id` → агент уже взял (раздел 7.3).
        self._injections: dict[str, bool] = {}
        # Ход модели идёт и принимает влитые сообщения: открыт обычный ход
        # (не сжатие контекста), результат ещё не прочитан.
        self._injectable = False
        # Маршрут последнего хода — и прерванного (таймаут, остановка): им ход
        # выполнялся, он попадает в `node_logs` (раздел 19.7).
        self.turn_route: TurnRoute | None = None
        self._lock = asyncio.Lock()
        self._session_id: str | None = None
        # Ход начат (`query()` отправлен), а его `ResultMessage` ещё не
        # прочитан — только такой ход есть смысл прерывать.
        self._turn_open = False
        # Раздел 6.4: текст хода, полученный к этому моменту, — чтобы при
        # остановке, таймауте или падении CLI он не пропал из `node_logs`.
        self._turn_text_parts: list[str] = []
        # В поток хода уже ушёл текст: следующий текстовый блок отделяется.
        self._turn_streamed_text = False
        # Фрагменты блока, который ещё пишется: в `_turn_text_parts` блок попадает
        # целиком, когда SDK его завершит, а при остановке посреди блока
        # собранное иначе пропало бы.
        self._turn_pending_stream: list[str] = []
        self.user_wait_clock = UserWaitClock()
        # Прогресс текущего (или последнего) хода — для причины таймаута ноды.
        self.turn_progress = agent_metrics.TurnProgress()
        # Служебная строка трекера (например, о добавленных репозиториях,
        # раздел 3.2) — уходит первой строкой следующего обычного хода.
        self._pending_notice: str | None = None

    def prompt_text(self, key: str) -> str:
        return prompt_text(key, self._prompt_texts)

    def publication_error(self) -> str | None:
        return self._publication_guard.error() if self._publication_guard else None

    def take_partial_turn_text(self) -> str | None:
        """
        Текст прерванного хода (раздел 6.4), полученный до остановки, таймаута
        или падения CLI. Буфер очищается: текст попадает ровно в одну запись.
        """
        pending = "".join(self._turn_pending_stream)
        text = _join_text_blocks([*self._turn_text_parts, pending]) or None
        self._turn_text_parts = []
        self._turn_pending_stream = []
        return text

    def turn_text_length(self) -> int:
        """
        Длина ответа текущего хода, полученного к этому моменту, — в тех же
        символах, что и итоговый текст хода (раздел 15.2: место решения
        пользователя в ответе).
        """
        return len(_join_text_blocks(self._turn_text_parts))

    @property
    def session_id(self) -> str | None:
        """`session_id` из последнего `ResultMessage` — None до первого ответа."""
        return self._session_id

    @property
    def _runs_cli(self) -> bool:
        """Задача без LLM-аккаунта работает без процесса CLI — сессии в логах нет."""
        return not isinstance(self._client, OfflineAgentClient)

    async def connect(self) -> None:
        async with self._lock:
            started_at = time.monotonic()
            await self._client.connect()
            if self._runs_cli:
                logger.info(
                    "session_connected",
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                )

    async def disconnect(self) -> None:
        async with self._lock:
            started_at = time.monotonic()
            try:
                await self._client.disconnect()
            finally:
                await self.drain_activity()
            if self._runs_cli:
                logger.info(
                    "session_disconnected",
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                )

    async def replace_client(self, client: ClaudeAgentClientProtocol) -> None:
        """
        Пересоздаёт процесс CLI между ходами (раздел 6.5, переподключение моста).

        Новый клиент подключается раньше, чем отключается старый: если
        подключение не удалось, сессия остаётся на прежнем процессе.
        """
        async with self._lock:
            await client.connect()
            previous = self._client
            self._client = client
            self._prompt_texts = dict(getattr(client, "prompt_texts", {}))
            # Незавершённый ход (если был) ушёл вместе со старым процессом.
            self._turn_open = False
            try:
                await previous.disconnect()
            except Exception:  # noqa: BLE001 — старый процесс уже не нужен, сбой вторичен
                logger.exception("session_previous_client_disconnect_failed")
            logger.info("session_client_replaced")

    async def interrupt(self) -> None:
        async with self._lock:
            await self._client.interrupt()
            logger.info("session_interrupted")

    async def abort_turn(
        self,
        *,
        drain_timeout_seconds: float = _ABORT_DRAIN_TIMEOUT_SECONDS,
    ) -> None:
        """
        Прерывает ход, чей `send_and_collect_text` уже отменён снаружи
        (таймаут ноды, кнопка «Остановить»).

        После `interrupt()` CLI дописывает в поток итоговый `ResultMessage`
        прерванного хода — если его не вычитать, следующий запрос получит
        чужой ответ вместо своего. Ожидание хвоста ограничено по времени:
        прерывание не должно подвешивать воркер.

        Если хода нет (остановка пришла до отправки запроса или после его
        завершения), прерывать нечего: `interrupt()` простаивающему CLI
        лишь подвесил бы воркер на ожидании хвоста, которого не будет.
        """
        async with self._lock:
            if not self._turn_open:
                logger.info("session_abort_skipped_no_open_turn")
                return
            if self._on_abort is not None:
                await self._on_abort()
            await self._interrupt_open_turn(drain_timeout_seconds=drain_timeout_seconds)
            logger.info("session_turn_aborted")

    async def _interrupt_open_turn(self, *, drain_timeout_seconds: float) -> None:
        """
        `interrupt()` и вычитка хвоста прерванного хода — под мьютексом вызывающего.
        """
        self._injectable = False
        # Не взятые влитые сообщения CLI иначе выполнил бы следующим ходом (раздел 7.3).
        await self._return_all_injections()
        await self._client.interrupt()

        async def drain() -> None:
            async for message in self._client.receive_response():
                if isinstance(message, ResultMessage):
                    return

        try:
            await asyncio.wait_for(drain(), timeout=drain_timeout_seconds)
        except TimeoutError:
            logger.warning("session_abort_drain_timed_out")
        self._turn_open = False

    def injection_refusal(self) -> str | None:
        """
        Почему сейчас нельзя влить сообщение в ход (раздел 7.3); `None` — можно.
        Нет хода модели — `no_turn`, ход ждёт решения пользователя — `awaiting_decision`.
        """
        if not self._injectable or not self._turn_open:
            return "no_turn"
        if self.user_wait_clock.is_waiting():
            return "awaiting_decision"
        return None

    async def inject_prompt(self, text: str, message_id: str) -> None:
        """
        Вливает сообщение в идущий ход (раздел 7.3): агент увидит его на ближайшей
        границе инструмента, ответ войдёт в вывод текущего хода. Не берёт мьютекс
        сессии — ход держит его до конца; `InjectionRefusedError`, если хода нет.
        """
        reason = self.injection_refusal()
        if reason is not None:
            raise InjectionRefusedError(reason)
        self._injections[message_id] = False
        try:
            await self._client.inject_message(text, message_id)
        except BaseException:
            self._injections.pop(message_id, None)
            raise
        logger.info("session_message_injected", message_id=message_id)

    async def cancel_injection(self, message_id: str) -> bool:
        """
        Возвращает влитое сообщение, пока агент его не взял (раздел 7.3); `False`,
        если поздно (взято) или такого сообщения нет.
        """
        if self._injections.get(message_id, True):
            return False
        cancelled = await self._client.cancel_injected_message(message_id)
        if cancelled:
            self._injections.pop(message_id, None)
            logger.info("session_injection_cancelled", message_id=message_id)
        return cancelled

    async def _note_taken_injection(self, message: Message) -> None:
        """Эхо влитого сообщения (`replay-user-messages`): агент его взял."""
        if not isinstance(message, UserMessage) or message.uuid is None:
            return
        if self._injections.get(message.uuid) is False:
            self._injections[message.uuid] = True
            logger.info("session_injection_taken", message_id=message.uuid)
            if self._injection_observer is not None:
                await self._injection_observer.taken(message.uuid)

    async def _settle_injections(self) -> None:
        """
        Конец хода: влитые, но не взятые сообщения снимаются с очереди CLI и
        возвращаются в очередь трекера. Если CLI уже начал сообщение отдельным
        ходом, его результат вычитывается — иначе он достался бы следующему запросу.
        """
        for message_id, taken in list(self._injections.items()):
            if taken:
                self._injections.pop(message_id, None)
                continue
            try:
                cancelled = await self._client.cancel_injected_message(message_id)
            except Exception as error:  # noqa: BLE001 — ход уже завершён успешно: сбой отмены его не портит
                # Сообщение не доказано взятым — лучше выполнить его ещё раз, чем потерять.
                logger.warning(
                    "session_injection_settle_failed",
                    message_id=message_id,
                    error_type=type(error).__name__,
                )
                cancelled = True
            self._injections.pop(message_id, None)
            if cancelled:
                if self._injection_observer is not None:
                    await self._injection_observer.returned(message_id)
                continue
            if self._injection_observer is not None:
                await self._injection_observer.taken(message_id)
            await self._drain_followup_turn()

    def _observe_publication(self, message: Message) -> None:
        """
        Учитывает публикацию в основном и дополнительном ходе влитого запроса.
        """
        if self._publication_guard is None:
            return
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    self._publication_guard.tool_started(block.id, block.name, block.input)
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    self._publication_guard.tool_finished(
                        block.tool_use_id,
                        error=bool(block.is_error),
                        content=block.content,
                    )

    async def _drain_followup_turn(self) -> None:
        stream = self._client.receive_response().__aiter__()
        timeout = _FOLLOWUP_FIRST_EVENT_SECONDS
        try:
            while True:
                message = await asyncio.wait_for(stream.__anext__(), timeout=timeout)
                self._observe_publication(message)
                timeout = _FOLLOWUP_EVENT_SECONDS
                if isinstance(message, ResultMessage):
                    return
        except (TimeoutError, StopAsyncIteration):
            return

    async def _return_all_injections(self) -> None:
        """
        Прерывание хода или падение CLI: не взятые сообщения возвращаются в очередь.
        """
        pending = [message_id for message_id, taken in self._injections.items() if not taken]
        self._injections.clear()
        for message_id in pending:
            try:
                cancelled = await self._client.cancel_injected_message(message_id)
            except Exception:  # noqa: BLE001 — процесс CLI мог уже упасть, сообщение всё равно не дойдёт
                cancelled = True
            if self._injection_observer is not None:
                if cancelled:
                    await self._injection_observer.returned(message_id)
                else:
                    await self._injection_observer.taken(message_id)

    async def set_permission_mode(self, mode: SdkPermissionMode) -> None:
        """
        Раздел 9.1/9.4: переключение режима разрешений посреди сессии
        (`plan_prompt` включает ``plan`` перед отправкой промта; после
        решения пользователя — режим, выбранный им, раздел 9.4).
        """
        async with self._lock:
            await self._client.set_permission_mode(mode)
            logger.info("session_permission_mode_changed", mode=mode)

    async def send_and_collect_text(
        self,
        prompt: str,
        *,
        effort: ReasoningEffort | None = None,
        node_type: NodeType | None = None,
        boundary: bool = True,
    ) -> SessionTurnResult:
        """
        Отправляет промт, дожидается ответа целиком, возвращает итог одним объектом.

        Раздел 6.2: единственная точка обращения к сессии — под мьютексом
        от отправки до получения `ResultMessage`, чтобы никакой другой
        вызов (ручной промт, следующая нода) не начался параллельно.
        Аккаунт хода (раздел 19.7) выбирается под тем же мьютексом до
        отправки и внутри хода не меняется; ``effort`` — уровень рассуждений
        ноды (None — аккаунта), ``node_type`` — тип ноды для выбора аккаунта,
        ``boundary`` — ход начинает ноду, её повтор или ручной запрос: только
        на границе аккаунт меняется со сжатием контекста `/compact`.
        """
        async with self._lock:
            # До выбора аккаунта: таймаут на этом этапе не должен показать
            # прогресс прошлого хода.
            if self._publication_guard is not None:
                self._publication_guard.reset()
            progress = self.turn_progress = agent_metrics.TurnProgress()
            route = await self._route(effort=effort, node_type=node_type, boundary=boundary)
            # Только после выбора аккаунта: ворота лимита (`LlmLimitWaitError`)
            # и отсутствие аккаунта не должны стереть строку, ход ещё не начат.
            prompt = self._with_pending_notice(prompt, boundary=boundary)
            logger.info("session_query_started", prompt_length=len(prompt))
            turn_started_at = time.monotonic()
            first_event_at: float | None = None
            tool_call_count = 0
            subagent_call_count = 0
            tool_started_at: dict[str, float] = {}
            tool_durations_ms: list[int] = []
            tool_error_count = 0
            self._turn_open = True
            self._injectable = True
            try:
                self._turn_text_parts = []
                self._turn_pending_stream = []
                self._turn_streamed_text = False
                await self._client.query(prompt)
                text_parts = self._turn_text_parts
                result: ResultMessage | None = None
                assistant_error: str | None = None
                tool_log_count = 0
                tool_log_limit_reported = False
                tool_finished_log_count = 0
                async for message in self._client.receive_response():
                    # Раздел 7.4: любое событие хода — активность, от неё идёт таймаут ноды.
                    progress.mark_activity(time.monotonic(), self.user_wait_clock.waited_seconds())
                    await self._observe_activity(message)
                    await self._note_taken_injection(message)
                    if first_event_at is None:
                        first_event_at = time.monotonic()
                    if isinstance(message, AssistantMessage | StreamEvent | ResultMessage):
                        progress.model_responded = True
                    if isinstance(message, StreamEvent):
                        await self._forward_text_delta(message)
                    if isinstance(message, RateLimitEvent) and self._on_rate_limit is not None:
                        await self._on_rate_limit(message.rate_limit_info)
                    self._observe_publication(message)
                    if isinstance(message, AssistantMessage):
                        if message.error is not None:
                            assistant_error = message.error
                        for block in message.content:
                            if (
                                isinstance(block, ToolUseBlock)
                                and agent_metrics.diagnostics_enabled()
                            ):
                                tool_call_count += 1
                                tool_started_at[block.id] = time.monotonic()
                                progress.tool_started(block.id, block.name)
                                if block.name in {"Agent", "Task"}:
                                    subagent_call_count += 1
                                if tool_log_count >= agent_metrics.TOOL_LOG_EVENT_LIMIT:
                                    if not tool_log_limit_reported:
                                        logger.info(
                                            "session_tool_log_limit_reached",
                                            limit=agent_metrics.TOOL_LOG_EVENT_LIMIT,
                                        )
                                        tool_log_limit_reported = True
                                    continue
                                tool_log_count += 1
                                logger.info(
                                    "session_tool_started",
                                    tool_name=block.name,
                                    tool_input=agent_metrics.tool_input_preview(block.input),
                                    parent_tool_use_id=message.parent_tool_use_id,
                                )
                            elif isinstance(block, ToolUseBlock):
                                tool_call_count += 1
                                tool_started_at[block.id] = time.monotonic()
                                progress.tool_started(block.id, block.name)
                                if block.name in {"Agent", "Task"}:
                                    subagent_call_count += 1
                        own_blocks = _own_text_blocks(message)
                        text_parts.extend(own_blocks)
                        if own_blocks:
                            # Блок завершён и теперь целиком в `text_parts`.
                            self._turn_pending_stream = []
                    if isinstance(message, UserMessage) and isinstance(message.content, list):
                        for result_block in message.content:
                            if isinstance(result_block, ToolResultBlock):
                                tool_name = progress.tool_finished(result_block.tool_use_id)
                                started_at = tool_started_at.pop(result_block.tool_use_id, None)
                                duration_ms = (
                                    round((time.monotonic() - started_at) * 1000)
                                    if started_at is not None
                                    else None
                                )
                                if duration_ms is not None:
                                    tool_durations_ms.append(duration_ms)
                                if result_block.is_error:
                                    tool_error_count += 1
                                # Ошибки пишутся всегда, остальные — в пределах лимита хода.
                                if agent_metrics.diagnostics_enabled() and (
                                    result_block.is_error
                                    or tool_finished_log_count < agent_metrics.TOOL_LOG_EVENT_LIMIT
                                ):
                                    tool_finished_log_count += 1
                                    agent_metrics.log_tool_finished(
                                        tool_name=tool_name,
                                        duration_ms=duration_ms,
                                        is_error=bool(result_block.is_error),
                                        content=result_block.content,
                                    )
                    if isinstance(message, ResultMessage):
                        result = message
            except ClaudeSDKError:
                await self._finish_interrupted_activity("failed")
                # Процесс CLI упал посреди хода: хвоста ответа уже не будет, и
                # `abort_turn` не должен ждать его у нового процесса (раздел 17.3).
                # Отмена корутины (остановка, таймаут) флаг не трогает — после
                # неё хвост вычитывает `abort_turn`.
                self._turn_open = False
                self._injectable = False
                await self._return_all_injections()
                logger.info(
                    "session_query_finished",
                    status="error",
                    duration_ms=round((time.monotonic() - turn_started_at) * 1000),
                    time_to_first_event_ms=(
                        round((first_event_at - turn_started_at) * 1000)
                        if first_event_at is not None
                        else None
                    ),
                    tool_call_count=tool_call_count,
                    subagent_call_count=subagent_call_count,
                    tool_error_count=tool_error_count,
                    tool_duration_max_ms=max(tool_durations_ms, default=None),
                    tool_duration_total_ms=sum(tool_durations_ms),
                )
                raise
            except asyncio.CancelledError:
                await self._finish_interrupted_activity("stopped")
                self._injectable = False
                logger.info(
                    "session_query_finished",
                    status="cancelled",
                    duration_ms=round((time.monotonic() - turn_started_at) * 1000),
                    time_to_first_event_ms=(
                        round((first_event_at - turn_started_at) * 1000)
                        if first_event_at is not None
                        else None
                    ),
                    tool_call_count=tool_call_count,
                    subagent_call_count=subagent_call_count,
                    tool_error_count=tool_error_count,
                    tool_duration_max_ms=max(tool_durations_ms, default=None),
                    tool_duration_total_ms=sum(tool_durations_ms),
                )
                raise
            self._injectable = False
            try:
                await self._settle_injections()
            finally:
                self._turn_open = False
            self._turn_text_parts = []
            self._turn_pending_stream = []
            if result is None:
                error_message = "Сессия завершила приём сообщений без ResultMessage"
                raise RuntimeError(error_message)
            self._session_id = result.session_id
            assistant_error = normalize_assistant_error(assistant_error, result)
            logger.info(
                "session_query_finished",
                is_error=result.is_error,
                status="error" if result.is_error else "success",
                assistant_error=assistant_error,
                session_id=result.session_id,
                duration_ms=round((time.monotonic() - turn_started_at) * 1000),
                time_to_first_event_ms=(
                    round((first_event_at - turn_started_at) * 1000)
                    if first_event_at is not None
                    else None
                ),
                tool_call_count=tool_call_count,
                subagent_call_count=subagent_call_count,
                tool_error_count=tool_error_count,
                tool_duration_max_ms=max(tool_durations_ms, default=None),
                tool_duration_total_ms=sum(tool_durations_ms),
            )
            account_transient = None
            if result.is_error and route is not None and self._router is not None:
                account_transient = await self._router.report_error(route, assistant_error)
            return SessionTurnResult(
                text=(
                    result.result
                    if result.result is not None and not result.is_error
                    else _join_text_blocks(text_parts)
                ),
                result=result,
                assistant_error=assistant_error,
                route=route,
                account_transient=account_transient,
            )

    def add_notice(self, notice: str | None) -> None:
        """Служебная строка трекера к следующему обычному ходу (раздел 3.2)."""
        if notice is None:
            return
        self._pending_notice = (
            notice if self._pending_notice is None else f"{self._pending_notice}\n{notice}"
        )

    def _with_pending_notice(self, prompt: str, *, boundary: bool) -> str:
        """
        Слэш-команда передаётся буквально (правило 2) — строка ждёт следующего
        обычного хода; продолжение хода (не граница) её тоже не получает.
        """
        if self._pending_notice is None or not boundary or prompt.lstrip().startswith("/"):
            return prompt
        notice, self._pending_notice = self._pending_notice, None
        return f"{notice}\n\n{prompt}"

    async def _route(
        self,
        *,
        effort: ReasoningEffort | None,
        node_type: NodeType | None,
        boundary: bool,
    ) -> TurnRoute | None:
        self.turn_route = None
        if self._router is None or not self._runs_cli:
            return None
        plan = await self._router.plan_turn(
            effort=effort,
            node_type=node_type,
            boundary=boundary,
            has_history=self._session_id is not None,
        )
        self.turn_route = plan.route
        if plan.compact_with is not None:
            compacted = await self._compact(plan.compact_with)
            await self._router.finish_compaction(plan, succeeded=compacted)
            self.turn_route = dataclasses.replace(plan.route, context_compacted=compacted)
        return self.turn_route

    async def _compact(self, route: TurnRoute) -> bool:
        """
        Служебный ход `/compact` перед ходом на новом аккаунте (раздел 19.7):
        ответ не транслируется и в `node_logs` не пишется. Ошибка или
        превышение `COMPACT_TIMEOUT_SECONDS` сообщается аккаунту сжатия либо
        в журнал, а ход на новом аккаунте всё равно идёт. Время сжатия в
        таймаут ноды не входит (`user_wait_clock`).
        """
        assert self._router is not None
        logger.info("session_compaction_started", account_id=str(route.account_id))
        self._turn_open = True
        self._turn_text_parts = []
        self._turn_pending_stream = []
        self.user_wait_clock.begin()
        try:
            async with asyncio.timeout(COMPACT_TIMEOUT_SECONDS):
                result, assistant_error = await self._collect_compaction()
        except TimeoutError:
            logger.warning("session_compaction_timed_out", account_id=str(route.account_id))
            await self._interrupt_open_turn(drain_timeout_seconds=_ABORT_DRAIN_TIMEOUT_SECONDS)
            return False
        except ClaudeSDKError:
            self._turn_open = False
            raise
        finally:
            self.user_wait_clock.end()
        self._turn_open = False
        if result is None:
            logger.warning("session_compaction_without_result")
            return False
        self._session_id = result.session_id
        if result.is_error:
            assistant_error = normalize_assistant_error(assistant_error, result)
            logger.warning("session_compaction_failed", assistant_error=assistant_error)
            await self._router.report_error(route, assistant_error)
            return False
        return True

    async def _collect_compaction(self) -> tuple[ResultMessage | None, str | None]:
        """Итог хода `/compact` и ошибка ассистента, если была."""
        result: ResultMessage | None = None
        assistant_error: str | None = None
        await self._client.query(COMPACT_COMMAND)
        async for message in self._client.receive_response():
            if isinstance(message, AssistantMessage) and message.error is not None:
                assistant_error = message.error
            if isinstance(message, ResultMessage):
                result = message
        return result, assistant_error

    def activity_expected_events(self, node_id: uuid.UUID) -> int | None:
        getter = getattr(self._on_activity, "expected_events", None)
        value = getter(node_id) if getter is not None else None
        return value if isinstance(value, int) else None

    async def drain_activity(self) -> None:
        drain = getattr(self._on_activity, "drain", None)
        if drain is not None:
            await drain()

    async def _emit_activity(self, event: dict[str, Any]) -> None:
        if self._on_activity is not None:
            try:
                async with asyncio.timeout(_ACTIVITY_CALLBACK_TIMEOUT_SECONDS):
                    await self._on_activity(event)
            except Exception:
                logger.warning("activity_callback_failed")

    async def _finish_interrupted_activity(self, status: str) -> None:
        if self._turn_pending_stream:
            await self._emit_activity(
                {
                    "kind": "text",
                    "event_id": str(uuid.uuid4()),
                    "summary": "Текст до прерывания",
                    "details": "".join(self._turn_pending_stream),
                }
            )
        await self._emit_activity(
            {
                "kind": "turn_end",
                "event_id": str(uuid.uuid4()),
                "summary": "Выполнение прервано",
                "status": status,
                "details_truncated": status == "failed",
            }
        )

    async def _observe_activity(self, message: Any) -> None:
        if self._on_activity is None:
            return
        if isinstance(message, StreamEvent):
            return  # Полные блоки ниже не разрезают секреты между пакетами.
        if isinstance(message, SystemMessage):
            summary = activity_status(message.subtype, message.data)
            if summary is not None:
                await self._emit_activity(
                    {
                        "kind": "status",
                        "event_id": str(uuid.uuid4()),
                        "summary": summary,
                    }
                )
        await self._observe_background_activity(message)
        if isinstance(message, AssistantMessage):
            await self._observe_assistant_activity(message)
        if isinstance(message, UserMessage):
            await self._observe_tool_results(message)
        if isinstance(message, ResultMessage):
            await self._emit_activity(
                {
                    "kind": "turn_end",
                    "event_id": str(uuid.uuid4()),
                    "summary": "Ход завершён",
                    "status": "failed" if message.is_error else "success",
                }
            )

    async def _observe_background_activity(self, message: Any) -> None:
        status: str
        if isinstance(message, TaskStartedMessage | TaskProgressMessage | TaskNotificationMessage):
            tool_id = message.tool_use_id or self._activity_tasks.get(
                message.task_id, message.task_id
            )
            self._activity_tasks[message.task_id] = tool_id
            if isinstance(message, TaskNotificationMessage):
                status = "success" if message.status == "completed" else message.status
                details = message.summary
            else:
                status = "running"
                details = message.description
            await self._emit_activity(
                {
                    "kind": "tool_progress",
                    "event_id": message.uuid,
                    "tool_call_id": tool_id,
                    "summary": "Работа фоновой операции",
                    "status": status,
                    "details": details,
                }
            )
        if isinstance(message, TaskUpdatedMessage) and message.status is not None:
            tool_id = self._activity_tasks.get(message.task_id, message.task_id)
            status = {"completed": "success", "killed": "stopped"}.get(
                message.status, message.status
            )
            await self._emit_activity(
                {
                    "kind": "tool_progress",
                    "event_id": message.uuid or str(uuid.uuid4()),
                    "tool_call_id": tool_id,
                    "summary": "Работа фоновой операции",
                    "status": status,
                }
            )

    async def _observe_assistant_activity(self, message: AssistantMessage) -> None:
        parent = message.parent_tool_use_id
        for index, block in enumerate(message.content):
            block_id = f"{message.uuid or message.message_id or uuid.uuid4()}:{index}"
            if isinstance(block, ToolUseBlock):
                await self._emit_activity(
                    {
                        "kind": "tool_start",
                        "event_id": block.id,
                        "tool_call_id": block.id,
                        "parent_id": parent,
                        "summary": block.name,
                        "status": "running",
                        "details": block.input,
                    }
                )
            elif isinstance(block, ThinkingBlock):
                await self._emit_activity(
                    {
                        "kind": "thinking",
                        "event_id": block_id,
                        "parent_id": parent,
                        "summary": "Рассуждения",
                        "details": block.thinking,
                    }
                )
            elif isinstance(block, TextBlock):
                # Корневой текст уже поступает дельтами; полные сообщения нужны и
                # провайдерам без дельт, и субагентам, чьи дельты SDK не передаёт.
                await self._emit_activity(
                    {
                        "kind": "text",
                        "event_id": block_id,
                        "parent_id": parent,
                        "summary": "Промежуточный текст",
                        "details": block.text,
                    }
                )

    async def _observe_tool_results(self, message: UserMessage) -> None:
        if isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    await self._emit_activity(
                        {
                            "kind": "tool_finish",
                            "event_id": block.tool_use_id,
                            "tool_call_id": block.tool_use_id,
                            "summary": "Ошибка инструмента"
                            if block.is_error
                            else "Действие завершено",
                            "status": "failed" if block.is_error else "success",
                            "details": block.content,
                        }
                    )

    async def _forward_text_delta(self, message: StreamEvent) -> None:
        # Копится всегда, даже без получателя потока: это буфер для остановки.
        if _starts_text_block(message) and self._turn_streamed_text:
            if self._turn_pending_stream:
                # Завершённый блок уже в `_turn_text_parts`: их разделитель добавит склейка.
                self._turn_pending_stream.append(TEXT_BLOCK_SEPARATOR)
            if self._on_text_delta is not None:
                await self._on_text_delta(TEXT_BLOCK_SEPARATOR)
            return
        text = _text_delta_of(message)
        if text is not None:
            self._turn_streamed_text = True
            self._turn_pending_stream.append(text)
            if self._on_text_delta is not None:
                await self._on_text_delta(text)
