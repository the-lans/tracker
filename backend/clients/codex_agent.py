"""
Codex App Server через закреплённый Python SDK и контейнер Tracker.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import re
import threading
import traceback
import uuid
from collections.abc import AsyncIterator, Mapping
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema
from openai_codex.client import CodexClient as CodexSdkClient
from openai_codex.client import CodexConfig
from openai_codex.generated.v2_all import TurnSteerResponse

from app_logging.config import get_logger
from clients.agent_permissions import PermissionCallback, PolicyServer, ToolDecision
from clients.agent_types import AgentError, AgentEvent, AgentFailure, failure_from_status
from clients.host_tools import HostTool

logger = get_logger("codex_tools")
MAX_TRACEBACK_FRAMES = 10

POLICY_DEADLINE_SECONDS = 610
COMPACT_TIMEOUT_SECONDS = 600
COMPACT_POLL_SECONDS = 0.25
CLIENT_CLOSE_TIMEOUT_SECONDS = 10
CONTAINER_STOP_TIMEOUT_SECONDS = 15
CONTAINER_STOP_ATTEMPTS = 3
CONTAINER_STOP_RETRY_SECONDS = 0.25
INSTANCE_ID_LENGTH = 12
CODEX_HOME_DIRECTORY = "codex"
_RESERVED_MCP_PREFIX = "mcp__"
_HOST_TOOL_PREFIX = "tracker_"


def _request_failure(method: str) -> dict[str, Any]:
    if method == "item/tool/call":
        return _tool_error("Вызов инструмента отменён")
    if method == "item/tool/requestUserInput":
        return {"answers": {}}
    return {"decision": "decline"}


def _tool_error(message: str) -> dict[str, Any]:
    return {"success": False, "contentItems": [{"type": "inputText", "text": message}]}


def _validation_error(error: jsonschema.ValidationError) -> str:
    # Не используем str(error): он содержит значения аргументов, включая секреты.
    if error.validator == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        return "Не заполнены обязательные поля: " + ", ".join(missing)
    field = ".".join(str(part) for part in error.absolute_path) or "запрос"
    reason = {
        "enum": "недопустимое значение",
        "type": "неверный тип",
        "additionalProperties": "переданы неизвестные поля",
    }.get(error.validator, "нарушено правило " + str(error.validator))
    return f"Некорректные аргументы инструмента: {field} — {reason}"


@dataclass(kw_only=True)
class CodexRuntimeConfig:
    cwd: str
    config_dir: Path
    cli_path: str | None
    env: Mapping[str, str]
    authorize: PermissionCallback
    resume: str | None = None
    fork: bool = False
    max_turns: int | None = None
    instructions: str = ""
    instruction_root: Path | None = None
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    host_tools: dict[str, HostTool] = field(default_factory=dict)


class CodexRuntime:
    def __init__(self, config: CodexRuntimeConfig) -> None:
        self.config = config
        # Префикс mcp__ зарезервирован Codex для настоящих MCP-серверов.
        self._tool_names = {
            (f"{_HOST_TOOL_PREFIX}{name}" if name.startswith(_RESERVED_MCP_PREFIX) else name): name
            for name in config.host_tools
        }
        self._has_history = bool(config.resume)
        self.native_id: str | None = config.resume
        self._client: Any = None
        self._turn_id: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._requests: set[concurrent.futures.Future[Any]] = set()
        self._requests_lock = threading.Lock()
        self._request_tasks: set[asyncio.Task[Any]] = set()
        self._owner_context = copy_context()
        self._closing = False
        self._instance = uuid.uuid4().hex[:INSTANCE_ID_LENGTH]
        self._policy = PolicyServer(
            config.config_dir / f"policy-{self._instance}.sock", self._authorize_hook
        )
        self._mode: str | None = None

    def _wire_text(self, text: str) -> str:
        names = {name: wire for wire, name in self._tool_names.items() if wire != name}
        if not names:
            return text
        pattern = r"(?<![\w-])(?:" + "|".join(map(re.escape, names)) + r")(?![\w-])"
        return re.sub(pattern, lambda match: names[match[0]], text)

    async def connect(self) -> None:
        if self._client is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._owner_context = copy_context()
        self._closing = False
        await self._policy.start()
        directory = self.config.config_dir / CODEX_HOME_DIRECTORY
        directory.mkdir(parents=True, exist_ok=True)
        env = {
            **self.config.env,
            "CODEX_HOME": str(directory),
            "TRACKER_SESSION_EXECUTABLE": "codex",
            "TRACKER_SESSION_INSTANCE_ID": self._instance,
            "TRACKER_LLM_TOKEN": self.config.env.get("ANTHROPIC_AUTH_TOKEN", ""),
            "TRACKER_POLICY_SOCKET": str(self._policy.path),
            "TRACKER_POLICY_TOKEN": self._policy.token,
        }
        gateway = self.config.env.get("ANTHROPIC_BASE_URL", "").rstrip("/")
        if not gateway:
            await self._policy.close()
            raise AgentError("Не настроен шлюз моделей для Codex")
        overrides = {
            "model_provider": "tracker",
            "model_providers.tracker.name": "Tracker",
            "model_providers.tracker.base_url": f"{gateway}/v1",
            "model_providers.tracker.env_key": "TRACKER_LLM_TOKEN",
            "model_providers.tracker.wire_api": "responses",
            "model_providers.tracker.supports_websockets": False,
            "model_providers.tracker.request_max_retries": 1,
            "model_providers.tracker.stream_max_retries": 1,
            "web_search": "disabled",
        }
        for name, server in self.config.mcp_servers.items():
            overrides[f"mcp_servers.{name}.url"] = server["url"]
            for key, value in server.get("headers", {}).items():
                variable = (
                    f"TRACKER_MCP_HEADER_{sum(k.startswith('TRACKER_MCP_HEADER_') for k in env)}"
                )
                env[variable] = value
                # CLI сохраняет кавычки в dotted key как часть имени заголовка.
                overrides[f"mcp_servers.{name}.env_http_headers.{key}"] = variable
        settings = tuple(
            f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in overrides.items()
        )
        self._client = CodexSdkClient(
            CodexConfig(
                codex_bin=self.config.cli_path,
                cwd=self.config.cwd,
                env=env,
                config_overrides=settings,
            ),
            approval_handler=self._request,
        )
        try:
            await asyncio.to_thread(self._client.start)
            await asyncio.to_thread(self._client.initialize)
        except Exception as exc:
            await self.close()
            raise AgentError("Не удалось запустить исполнитель Codex") from exc

    async def open_thread(self, *, model: str, mode: str | None = None) -> None:
        await self.connect()
        if self._turn_id is not None:
            raise AgentError("Предыдущий ход Codex ещё не завершён")
        self._mode = mode
        aliases = [f"{name} -> {wire}" for wire, name in self._tool_names.items() if wire != name]
        instructions = self._wire_text(self.config.instructions) + "\n".join(
            [
                "\nСоответствие имён инструментов (при вызове используйте транспортное имя):",
                *aliases,
            ]
        )
        options: dict[str, Any] = {
            "cwd": self.config.cwd,
            "model": model,
            "modelProvider": "tracker",
            "sandbox": "danger-full-access",
            "approvalPolicy": "never",
            "developerInstructions": instructions,
        }
        if self.native_id:
            method = self._client.thread_fork if self.config.fork else self._client.thread_resume
            response = await asyncio.to_thread(method, self.native_id, options)
            self.config.fork = False
        else:
            options["dynamicTools"] = [
                {
                    "type": "function",
                    "name": f"{_HOST_TOOL_PREFIX}{name}"
                    if name.startswith(_RESERVED_MCP_PREFIX)
                    else name,
                    "description": self._wire_text(tool.description),
                    "inputSchema": tool.schema(),
                    "deferLoading": False,
                }
                for name, tool in self.config.host_tools.items()
            ]
            response = await asyncio.to_thread(self._client.thread_start, options)
        self.native_id = response.thread.id

    async def events(
        self, prompt: str, *, model: str, effort: str, mode: str | None
    ) -> AsyncIterator[AgentEvent]:
        if self.native_id is None:
            await self.open_thread(model=model, mode=mode)
        assert self.native_id is not None
        options: dict[str, Any] = {
            "model": model,
            "effort": effort,
            "approvalPolicy": "never",
            # Внешняя изоляция — одноразовый контейнер с неизменяемой корневой ФС.
            "sandboxPolicy": {"type": "externalSandbox", "networkAccess": "enabled"},
        }
        if mode == "plan":
            options["collaborationMode"] = {
                "mode": "plan",
                "settings": {"model": model, "reasoning_effort": effort},
            }
        else:
            options["collaborationMode"] = {
                "mode": "default",
                "settings": {"model": model, "reasoning_effort": effort},
            }
        try:
            started = await asyncio.to_thread(
                self._client.turn_start,
                self.native_id,
                [{"type": "text", "text": prompt}],
                options,
            )
            self._has_history = True
            self._turn_id = started.turn.id
            async for event in self._stream(self._turn_id):
                yield event
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise AgentError("Соединение с исполнителем Codex прервано") from exc

    async def _stream(self, turn_id: str) -> AsyncIterator[AgentEvent]:
        while True:
            notification = await asyncio.to_thread(self._client.next_turn_notification, turn_id)
            payload = notification.payload
            data = (
                payload.model_dump(mode="json", by_alias=True)
                if hasattr(payload, "model_dump")
                else payload.params
            )
            item = data.get("item", {})
            if item.get("type") == "dynamicToolCall" and "tool" in item:
                item["tool"] = self._tool_names.get(item["tool"], item["tool"])
            yield AgentEvent(
                kind=notification.method,
                turn_id=turn_id,
                event_id=str(item.get("id") or data.get("itemId") or uuid.uuid4()),
                call_id=item.get("id") or data.get("itemId"),
                phase=item.get("phase"),
                payload=data,
            )
            if notification.method == "turn/completed":
                self._client.unregister_turn_notifications(turn_id)
                self._turn_id = None
                return

    async def steer(self, text: str, message_id: str) -> None:
        if self._turn_id is None:
            raise AgentError("Нет активного хода для вливания сообщения")
        await asyncio.to_thread(
            self._client.request,
            "turn/steer",
            {
                "threadId": self.native_id,
                "expectedTurnId": self._turn_id,
                "clientUserMessageId": message_id,
                "input": [{"type": "text", "text": text}],
            },
            response_model=TurnSteerResponse,
        )

    async def received_messages(self) -> set[str]:
        if self.native_id is None:
            return set()
        opened = self._client is None
        try:
            await self.connect()
            history = await asyncio.to_thread(self._client.thread_read, self.native_id, True)
            data = history.model_dump(mode="json", by_alias=True)
            return {
                item["clientId"]
                for turn in data["thread"]["turns"]
                for item in turn.get("items", [])
                if item.get("type") == "userMessage" and isinstance(item.get("clientId"), str)
            }
        except Exception as exc:
            raise AgentError("Не удалось подтвердить доставку влитых сообщений") from exc
        finally:
            if opened:
                await self.close()

    async def compact(self) -> None:
        if self.native_id is None or not self._has_history:
            return
        before = await asyncio.to_thread(self._client.thread_read, self.native_id, True)
        previous = {turn.id for turn in before.thread.turns}
        await asyncio.to_thread(self._client.thread_compact, self.native_id)
        # Сжатие создаёт отдельный ход без регистрации в thread_compact.
        # Проверяем завершение через историю, сохраняя события следующего запроса.
        async with asyncio.timeout(COMPACT_TIMEOUT_SECONDS):
            while True:
                history = await asyncio.to_thread(self._client.thread_read, self.native_id, True)
                turns = history.model_dump(mode="json", by_alias=True)["thread"]["turns"]
                if (
                    turns
                    and turns[-1]["id"] not in previous
                    and any(
                        item.get("type") == "contextCompaction" and item.get("completedAtMs")
                        for item in turns[-1].get("items", [])
                    )
                ):
                    if turns[-1]["status"] != "completed":
                        raise AgentError("Сжатие контекста Codex не завершено")
                    return
                await asyncio.sleep(COMPACT_POLL_SECONDS)

    async def interrupt(self) -> None:
        await self._policy.cancel_pending()
        await self._cancel_requests()
        if self._client is not None and self._turn_id is not None:
            await asyncio.to_thread(self._client.turn_interrupt, self.native_id, self._turn_id)

    async def close(self) -> None:
        self._closing = True
        client, self._client = self._client, None
        close_error: Exception | None = None
        stopped = False
        try:
            try:
                await self._policy.close()
            finally:
                await self._cancel_requests()
            if client is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(client.close), timeout=CLIENT_CLOSE_TIMEOUT_SECONDS
                    )
                except Exception as exc:
                    close_error = exc
        finally:
            try:
                stopped = await self._stop_container()
            finally:
                self._turn_id = None
        if close_error is not None:
            if not stopped:
                raise close_error
            logger.warning(
                "codex_client_close_failed_after_container_stop",
                error_type=type(close_error).__name__,
            )

    async def _stop_container(self) -> bool:
        spec = json.loads(self.config.env.get("TRACKER_SESSION_DOCKER_SPEC", "{}"))
        prefix = spec.get("name_prefix")
        if not prefix:
            return False
        name = f"{prefix}{self._instance}"
        for attempt in range(CONTAINER_STOP_ATTEMPTS):
            try:
                code, _, _ = await self._container_command("rm", "-f", name)
                if code == 0:
                    return True
            except (OSError, TimeoutError):
                pass
            # --rm может удалять контейнер одновременно с завершением SDK.
            # Ошибка команды удаления сама по себе не доказывает, что он ещё работает.
            try:
                code, output, error = await self._container_command(
                    "inspect", "--format", "{{.State.Running}}", name
                )
                if code == 0 and output.strip() == b"false":
                    logger.warning("codex_container_stopped_removal_unconfirmed", container=name)
                    return True
                if code != 0 and (b"No such container" in error or b"No such object" in error):
                    return True
            except (OSError, TimeoutError):
                pass
            if attempt + 1 < CONTAINER_STOP_ATTEMPTS:
                await asyncio.sleep(CONTAINER_STOP_RETRY_SECONDS)
        raise AgentError("Не подтверждена остановка контейнера Codex")

    async def _container_command(self, *args: str) -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            output, error = await asyncio.wait_for(
                proc.communicate(), timeout=CONTAINER_STOP_TIMEOUT_SECONDS
            )
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()
            raise
        assert proc.returncode is not None
        return proc.returncode, output, error

    async def _cancel_requests(self) -> None:
        with self._requests_lock:
            pending = list(self._requests)
        for future in pending:
            future.cancel()
        tasks = list(self._request_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _tracked_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._closing:
            raise AgentError("Исполнитель останавливается")
        task = asyncio.current_task()
        assert task is not None
        self._request_tasks.add(task)
        try:
            async with asyncio.timeout(POLICY_DEADLINE_SECONDS):
                return await self._handle_request(method, params)
        finally:
            self._request_tasks.discard(task)

    async def _authorize_hook(self, name: str, args: dict[str, Any]) -> ToolDecision:
        name = self._tool_names.get(name, name)
        # Host tools проверяются в воркере непосредственно перед побочным эффектом.
        if name in self.config.host_tools:
            return ToolDecision(True)
        return await self.config.authorize(name, args)

    def _request(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if self._closing:
            return _request_failure(method)
        if self._loop is None:
            return (
                _tool_error("Исполнитель инструмента ещё не готов")
                if method == "item/tool/call"
                else _request_failure(method)
            )
        future = self._owner_context.copy().run(
            asyncio.run_coroutine_threadsafe,
            self._tracked_request(method, params or {}),
            self._loop,
        )
        with self._requests_lock:
            self._requests.add(future)
        try:
            return future.result(timeout=POLICY_DEADLINE_SECONDS + CLIENT_CLOSE_TIMEOUT_SECONDS)
        except concurrent.futures.CancelledError:
            return _request_failure(method)
        except TimeoutError:
            future.cancel()
            self._owner_context.copy().run(logger.warning, "codex_tool_timeout", method=method)
            return (
                _tool_error(
                    "Истекло время выполнения инструмента; результат операции не подтверждён"
                )
                if method == "item/tool/call"
                else _request_failure(method)
            )
        except Exception as exc:
            future.cancel()
            if self._closing:
                return _request_failure(method)
            return self._request_error(method, exc)
        finally:
            with self._requests_lock:
                self._requests.discard(future)

    def _request_error(self, method: str, exc: Exception) -> dict[str, Any]:
        error_id = uuid.uuid4().hex[:INSTANCE_ID_LENGTH]
        # Записываем место ошибки без аргументов, текста исключения и локальных переменных.
        frames = traceback.extract_tb(exc.__traceback__)[-MAX_TRACEBACK_FRAMES:]
        self._owner_context.copy().run(
            logger.error,
            "codex_tool_failed",
            method=method,
            error_id=error_id,
            error_type=type(exc).__name__,
            traceback_frames=[f"{frame.filename}:{frame.lineno}:{frame.name}" for frame in frames],
        )
        return (
            _tool_error(f"Ошибка выполнения инструмента ({type(exc).__name__}). Код: {error_id}")
            if method == "item/tool/call"
            else _request_failure(method)
        )

    async def _handle_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "item/tool/call":
            requested = params.get("tool")
            if not isinstance(requested, str):
                return _tool_error("Некорректное имя инструмента")
            name = self._tool_names.get(requested, requested)
            tool = self.config.host_tools.get(name)
            if tool is None:
                return _tool_error("Инструмент недоступен в текущей сессии")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                return _tool_error("Аргументы инструмента должны быть объектом")
            # Проверяем аргументы в воркере независимо от схемы, полученной моделью.
            try:
                jsonschema.validate(arguments, tool.schema())
            except jsonschema.ValidationError as exc:
                logger.warning("codex_tool_invalid_arguments", tool=name, rule=exc.validator)
                return _tool_error(_validation_error(exc))
            if name not in {"tracker_submit_plan", "tracker_ask_questions"}:
                decision = await self.config.authorize(name, arguments)
                if not decision.allow:
                    return {
                        "success": False,
                        "contentItems": [{"type": "inputText", "text": decision.message}],
                    }
                arguments = decision.updated_input or arguments
            result = await tool.handler(arguments)
            return {
                "success": not result.get("is_error", False),
                "contentItems": [
                    {"type": "inputText", "text": item["text"]}
                    for item in result.get("content", [])
                    if item.get("type") == "text"
                ],
            }
        if method == "item/tool/requestUserInput":
            questions = params.get("questions", [])
            decision = await self.config.authorize("AskUserQuestion", {"questions": questions})
            answered = (decision.updated_input or {}).get("answers", {})
            return {
                "answers": {
                    question["id"]: {"answers": [answered.get(question["question"], "")]}
                    for question in questions
                }
            }
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            # Повышение привилегий не обходит политику разрешений Tracker.
            return {"decision": "decline"}
        return {}


def codex_failure(error: dict[str, Any] | None) -> AgentFailure:
    info = (error or {}).get("codexErrorInfo", {})
    if isinstance(info, dict):
        for details in info.values():
            if isinstance(details, dict) and isinstance(details.get("httpStatusCode"), int):
                return failure_from_status(details["httpStatusCode"])
    if isinstance(info, str) and info in ("serverOverloaded", "server_overloaded"):
        return AgentFailure("server_overloaded", True, "network")
    if info == "contextWindowExceeded":
        return AgentFailure("invalid_request", False, "runtime")
    return failure_from_status(None)
