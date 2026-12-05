"""
Пакетная запись безопасных событий SDK и уведомления существующего канала.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections import deque
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app_logging.config import get_logger
from db.session import async_session_factory
from services.agent_activity import append_activity
from services.output_stream import output_channel_name
from services.plan_mode import ActiveNodeContext
from services.template_context import resolve_task_env

logger = get_logger("agent_activity")
DETAIL_BYTES = 4096
NOTIFICATION_TIMEOUT_SECONDS = 0.25
QUEUE_LIMIT = 32
QUEUED_DETAILS_BYTES = 64 * 1024
DATABASE_TIMEOUT_SECONDS = 1.0
DRAIN_TIMEOUT_SECONDS = 3.0
SUMMARY_CHARACTERS = 180
DETAIL_LIST_ITEMS = 30
SENSITIVE_FILE_DETAILS = "Подробности скрыты: потенциально секретные данные"
# Только инструменты с прямыми файловыми аргументами, без исполнения команд.
DETAIL_TOOLS = frozenset({"Read", "Grep", "Glob", "Edit", "Write"})
# Совпадение консервативное: кавычки и разделители shell не меняют чувствительность.
SENSITIVE_FILE = re.compile(
    r"\.env|\.netrc|access(?:_task)?\.txt|credentials|id_rsa|id_ed25519",
    re.I,
)
SENSITIVE = re.compile(
    r"password|passwd|secret|token|authorization|cookie|credential|private.?key|api.?key|access.?key|database.?url|connection.?string|^dsn$|signature|^key$",
    re.I,
)
ASSIGNMENT = re.compile(
    r"(?i)((?:password|passwd|secret|token|api[_-]?key|authorization|cookie|credential|signature|sig)[\w-]*[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)",
)
PEM = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)", re.S)
TOKENS = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]+|glpat-[A-Za-z0-9_-]+|xox[baprs]-[A-Za-z0-9-]+)\b"
)


def safe_text(value: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in secrets:
        value = value.replace(secret, "***")
    value = PEM.sub("[скрыт приватный ключ]", value)
    value = TOKENS.sub("***", value)
    value = re.sub(r"(?i)\bBearer\s+\S+", "Bearer ***", value)
    # Любая схема URI, включая PostgreSQL, Redis, MongoDB и AMQP.
    value = re.sub(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^\s/@]+@", r"\1***@", value)
    # Маскируется вся строка авторизации, а не только слово Basic/Digest.
    value = re.sub(
        r"(?im)((?:proxy-)?authorization|cookie|set-cookie)([\"']?\s*[:=]\s*)[^\r\n]+",
        r"\1\2***",
        value,
    )
    return ASSIGNMENT.sub(r"\1***", value)


def safe_details(value: Any, secrets: tuple[str, ...]) -> tuple[str, bool]:
    list_clipped = False

    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                str(k): "***" if SENSITIVE.search(str(k)) else clean(v) for k, v in item.items()
            }
        if isinstance(item, list):
            nonlocal list_clipped
            list_clipped = list_clipped or len(item) > DETAIL_LIST_ITEMS
            return [clean(v) for v in item[:DETAIL_LIST_ITEMS]]
        if isinstance(item, str):
            return safe_text(item, secrets)
        return item

    text = clean(value)
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, default=str)
    encoded = text.encode("utf-8")
    return encoded[:DETAIL_BYTES].decode("utf-8", errors="ignore"), len(
        encoded
    ) > DETAIL_BYTES or list_clipped


def _has_sensitive_file(value: Any) -> bool:
    if isinstance(value, str):
        return SENSITIVE_FILE.search(value) is not None
    if isinstance(value, dict):
        return any(
            _has_sensitive_file(key) or _has_sensitive_file(item) for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_has_sensitive_file(item) for item in value)
    return False


class ActivityPublisher:
    def __init__(self, redis: Redis, context: ActiveNodeContext) -> None:
        self.redis = redis
        self.context = context
        self.node_id: uuid.UUID | None = None
        self.pending: list[dict[str, Any]] = []
        self._queue: deque[tuple[uuid.UUID, uuid.UUID, dict[str, Any]]] = deque()
        self._worker: asyncio.Task[None] | None = None
        self._expected: dict[uuid.UUID, int] = {}
        self.secrets: tuple[str, ...] = ()
        self.incomplete = False
        self.lost_node_id: uuid.UUID | None = None

    def expected_events(self, node_id: uuid.UUID) -> int | None:
        return self._expected.get(node_id)

    async def __call__(self, event: dict[str, Any]) -> None:
        # Только ограниченное помещение в очередь — никаких SQL/Redis в пути SDK.
        node_id, task_id = self.context.node_log_id, self.context.task_id
        if node_id is None or task_id is None or event.get("kind") == "flush":
            return
        self._expected[node_id] = self._expected.get(node_id, 0) + 1
        captured = dict(event)
        self._protect_tool_details(payload=captured)
        if len(self._queue) >= QUEUE_LIMIT:
            return  # Ожидаемый счётчик позволит достоверно показать потерю после завершения.
        details = captured.get("details")
        if (
            details is not None
            and len(json.dumps(details, ensure_ascii=False, default=str).encode())
            > QUEUED_DETAILS_BYTES
        ):
            captured.pop("details")
            captured["details_truncated"] = True
        self._queue.append((node_id, task_id, captured))
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())

    @staticmethod
    def _protect_tool_details(*, payload: dict[str, Any]) -> None:
        kind = payload.get("kind")
        if kind not in {"tool_start", "tool_finish", "tool_progress"} or "details" not in payload:
            return
        # SDK не подтверждает реальный источник результата: Read может пройти
        # через ссылку, Grep — прочитать несколько файлов. Одного имени пути мало.
        if kind != "tool_start":
            payload["details"] = SENSITIVE_FILE_DETAILS
            return
        details = payload["details"]
        if (
            payload.get("summary") not in DETAIL_TOOLS
            or details is None
            or payload.get("details_truncated")
            or _has_sensitive_file(details)
        ):
            payload["details"] = SENSITIVE_FILE_DETAILS
        elif payload.get("summary") in {"Edit", "Write"}:
            # Содержимое записи и замен может быть скопировано из секретного файла.
            path = details.get("file_path") if isinstance(details, dict) else None
            payload["details"] = (
                {"file_path": path} if isinstance(path, str) else SENSITIVE_FILE_DETAILS
            )

    async def _run(self) -> None:
        while self._queue:
            node_id, task_id, event = self._queue.popleft()
            await self._write(node_id, task_id, event)

    async def drain(self) -> None:
        if self._worker is not None and not self._worker.cancelled():
            try:
                await asyncio.wait_for(asyncio.shield(self._worker), timeout=DRAIN_TIMEOUT_SECONDS)
            except TimeoutError:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)
                self._queue.clear()

    async def _write(self, node_id: uuid.UUID, task_id: uuid.UUID, event: dict[str, Any]) -> None:
        try:
            if self.node_id != node_id:
                await self._load_context(node_id=node_id, task_id=task_id)
            if event.get("kind") != "flush":
                self.pending.append(self._prepare_payload(event))
            # SDK уже объединил токены в законченный блок: это единица записи,
            # а не строка на каждый токен. Не задерживаем пояснение перед ожиданием.
            if self.pending:
                batch, self.pending = self.pending, []
                async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), async_session_factory() as db:
                    sequence = await append_activity(
                        db,
                        node_log_id=node_id,
                        task_id=task_id,
                        events=batch,
                    )
                # Это лишь сигнал перечитать durable-журнал: потерянный сигнал восполняется REST.
                try:
                    async with asyncio.timeout(NOTIFICATION_TIMEOUT_SECONDS):
                        await self.redis.publish(
                            output_channel_name(task_id),
                            json.dumps(
                                {
                                    "type": "activity_changed",
                                    "node_log_id": str(node_id),
                                    "sequence": sequence,
                                }
                            ),
                        )
                except (RedisError, TimeoutError):
                    logger.warning("activity_notification_failed", node_log_id=str(node_id))
        except Exception:
            # Любая ошибка необязательного журнала изолирована от выполнения промпта.
            # Никогда не публикуем repr исключения: в нём могут оказаться параметры SQL.
            logger.warning("activity_delivery_failed", node_log_id=str(node_id))
            self.pending = []
            self.incomplete = True
            self.lost_node_id = node_id

    async def _load_context(self, *, node_id: uuid.UUID, task_id: uuid.UUID) -> None:
        self.pending = []
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), async_session_factory() as db:
            environment = await resolve_task_env(db, task_id=task_id)
        self.secrets = tuple(
            sorted(
                {
                    *environment.values(),
                    *(v for k, v in os.environ.items() if SENSITIVE.search(k)),
                }
                - {""},
                key=len,
                reverse=True,
            )
        )
        self.node_id = node_id
        self.incomplete = self.lost_node_id == node_id

    def _prepare_payload(self, event: dict[str, Any]) -> dict[str, Any]:
        payload = dict(event)
        payload["summary"] = safe_text(str(payload.get("summary", "")), self.secrets)[
            :SUMMARY_CHARACTERS
        ]
        if "details" in payload:
            payload["details"], clipped = safe_details(payload["details"], self.secrets)
            payload["details_truncated"] = bool(payload.get("details_truncated")) or clipped
        if self.incomplete:
            payload["details_truncated"] = True
        return payload
