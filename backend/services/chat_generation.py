"""
Очередь и изолированная LLM-сессия для подготовки ответа в чате.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import sqlalchemy as sa
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, RateLimitInfo
from claude_agent_sdk.types import McpServerConfig, ToolPermissionContext
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.agent_session import AgentSession as ClaudeCodeSession
from clients.claude_agent import TrackerSdkClient, build_claude_agent_options
from db.models.chats import Chat, ChatMessage
from db.models.users import User
from db.session import async_session_factory
from prompts.catalog import PromptTexts, prompt_text
from services.account_router import RATE_LIMIT
from services.agent_prompts import load_prompt_texts
from services.chat_activity import ChatActivityPublisher, activity_secrets
from services.chat_agent_files import build_chat_file_tools
from services.chat_followups import ChatFollowups, followup_query, settle_followups
from services.chat_generation_control import (
    ACTIVE_GENERATION as ACTIVE_GENERATION,
)
from services.chat_generation_control import (
    STOP_POLL_SECONDS,
    ChatGenerationStopped,
    finish_stop,
)
from services.chat_generation_errors import RETRY_DELAYS, RETRYABLE_ERRORS, generation_failure
from services.chat_history_policy import (
    direct_cutoff,
    prepare_direct_session,
    remember_direct_context,
)
from services.chat_llm import choose_chat_route
from services.chat_paths import chat_workdir, session_directory
from services.chat_prompts import render_chat_prompt
from services.chat_session_container import build_chat_cli_env, chat_config_dir
from services.chat_workspace import prepare_chat_workspace
from services.chats import context_messages_query, get_chat
from services.ci_turn_gate import CI_KEY_TTL_SECONDS, reservation_key
from services.claude_config import ensure_history_retention, history_retention_days
from services.crypto import decrypt, encrypt
from services.errors import ConflictError, ExternalServiceError, NotFoundError, ValidationError
from services.failure_classification import AUTHENTICATION_FAILED
from services.knowledge_agent import build_user_knowledge_tools
from services.knowledge_sections import section_snapshot
from services.knowledge_views import knowledge_mounts
from services.llm_account_checks import require_login
from services.llm_account_choice import LlmLimitWaitError
from services.llm_accounts import mark_account_rate_limited
from services.llm_routing import TurnRoute, llm_session_token, publish_route
from services.maintenance import ensure_not_in_maintenance, work_admission
from services.mcp_config import build_mcp_server_config
from services.redis_connection import redis_connection
from services.repository_mcp import repository_mcp_servers
from services.session_container import SESSION_CLI_PATH
from services.token_usage import UsageRecorder

logger = get_logger("chat_generation")
HEARTBEAT_SECONDS = 20
GENERATION_TIMEOUT_SECONDS = 1800
LIMIT_RECHECK_SECONDS = 60
ACCOUNT_ROUTE_ERRORS = frozenset({RATE_LIMIT, AUTHENTICATION_FAILED})
NO_BACKUP_ACCOUNT_MESSAGE = "Нет другого доступного LLM-аккаунта для продолжения"
ACCOUNT_SWITCHED_EVENT = "chat_generation_account_switched"


async def queue_generation(
    db: AsyncSession,
    *,
    user: User,
    chat_id: uuid.UUID,
    prompt: str = "",
    mode: Literal["draft", "discussion"] = "draft",
) -> Chat:
    prompt = prompt.strip()
    if mode == "discussion" and not prompt:
        raise ValidationError("Введите промпт для локального обсуждения")
    await ensure_not_in_maintenance()
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.generation_status in ACTIVE_GENERATION:
        raise ConflictError("Ответ уже формируется")
    if chat.delivery_status in ("sending", "unknown"):
        raise ConflictError("Сначала проверьте результат предыдущей отправки в Slack")
    await get_chat(db, user=user, chat_id=chat.id)
    await prepare_direct_session(db, chat)
    rendered = await render_chat_prompt(db, chat=chat, text=prompt)
    chat.generation_id = uuid.uuid4()
    chat.generation_mode = mode
    chat.generation_draft_snapshot = chat.draft
    db.add(
        ChatMessage(
            id=chat.generation_id,
            chat_id=chat.id,
            author=user.email,
            content="",
            local_prompt=prompt or "Сформировать ответ",
            local_status="queued",
        )
    )
    chat.generation_status = "queued"
    chat.generation_prompt = rendered.display
    chat.generation_input_encrypted = encrypt(rendered.text)
    chat.generation_error = None
    chat.generation_started_at = None
    chat.generation_next_attempt_at = None
    await db.commit()
    await db.refresh(chat)
    return chat


def _prompt(
    prompt: str,
    messages: list[ChatMessage],
    versions: list[dict[str, str]],
    texts: PromptTexts | None = None,
    *,
    discussion: bool = False,
) -> str:
    history = [
        {
            "автор": item.author,
            "текст": item.content,
            "вложения": item.attachments,
            "удалено": item.deleted,
            **({"локальный_промпт": item.local_prompt} if item.local_prompt is not None else {}),
        }
        for item in messages
    ]
    return prompt_text(
        "message.chat_discussion" if discussion else "message.chat_reply", texts
    ).format(
        repository_versions=json.dumps(versions, ensure_ascii=False),
        message_history=json.dumps(history, ensure_ascii=False, default=str),
        user_instructions=(
            (
                prompt.strip()
                if discussion
                else f"\nДополнительные указания пользователя: {prompt.strip()}"
            )
            if prompt.strip()
            else ""
        ),
    )


def output_permission(
    output: Path,
    cwd: Path,
    *,
    workspace: Path | None = None,
) -> Callable[
    [str, dict[str, Any], ToolPermissionContext],
    Awaitable[PermissionResultAllow | PermissionResultDeny],
]:
    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], _context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        operation = tool_name.lower() + " " + str(tool_input.get("method", "")).lower()
        if (
            tool_name.startswith("mcp__")
            and "slack" in operation
            and any(
                verb in operation
                for verb in ("send", "postmessage", "post_message", "upload", "reply", "publish")
            )
        ):
            return PermissionResultDeny(
                message=(
                    "Отправку в Slack выполняет пользователь кнопкой. "
                    "Подготовьте черновик и внутренние вложения."
                )
            )
        if tool_name in {"Read", "Glob", "Grep", "Bash", "write_stdin"} or tool_name.startswith(
            "mcp__"
        ):
            return PermissionResultAllow()
        if tool_name in {"Write", "Edit"}:
            raw = tool_input.get("file_path")
            if isinstance(raw, str):
                candidate = Path(raw)
                if not candidate.is_absolute():
                    candidate = cwd / candidate
                if workspace is not None and candidate.is_relative_to(cwd):
                    candidate = workspace / candidate.relative_to(cwd)
                try:
                    candidate.resolve().relative_to(output.resolve())
                except (ValueError, OSError):
                    pass
                else:
                    return PermissionResultAllow()
        return PermissionResultDeny(
            message="Разрешены чтение кода и запись только в каталог результатов чата"
        )

    return can_use_tool


async def _heartbeat(chat_id: uuid.UUID, generation_id: uuid.UUID, user_id: uuid.UUID) -> None:
    async with redis_connection() as redis:
        while True:
            async with async_session_factory() as db:
                still_running = await db.scalar(
                    sa.update(Chat)
                    .where(
                        Chat.id == chat_id,
                        Chat.generation_id == generation_id,
                        Chat.generation_status == "running",
                    )
                    .values(generation_started_at=datetime.now(UTC))
                    .returning(Chat.id)
                )
                await db.commit()
                if still_running is None:
                    raise RuntimeError("Сессия чата больше не принадлежит этому воркеру")
            await redis.expire(reservation_key(user_id, generation_id), CI_KEY_TTL_SECONDS)
            await asyncio.sleep(HEARTBEAT_SECONDS)


async def _switch_account(
    *,
    redis: Redis,
    user_id: uuid.UUID,
    generation_id: uuid.UUID,
    rejected_accounts: set[uuid.UUID],
) -> TurnRoute:
    async with async_session_factory() as db:
        user = await db.get(User, user_id)
        if user is None:
            raise NotFoundError("Владелец чата не найден")
        route = await choose_chat_route(
            db,
            redis,
            user=user,
            generation_id=generation_id,
            previous_id=None,
        )
    if route.account_id in rejected_accounts:
        raise ValidationError(NO_BACKUP_ACCOUNT_MESSAGE)
    await publish_route(redis, generation_id, route)
    return route


async def _watch_stop(chat_id: uuid.UUID, generation_id: uuid.UUID) -> None:
    while True:
        await asyncio.sleep(STOP_POLL_SECONDS)
        async with async_session_factory() as db:
            row = (
                await db.execute(
                    sa.select(Chat.generation_id, Chat.generation_status).where(Chat.id == chat_id)
                )
            ).first()
            if (
                row is None
                or row.generation_id != generation_id
                or row.generation_status == "stopping"
            ):
                raise ChatGenerationStopped


async def execute_generation(chat_id: uuid.UUID, generation_id: uuid.UUID) -> datetime | None:
    work = asyncio.create_task(_execute_generation(chat_id, generation_id))
    watcher = asyncio.create_task(_watch_stop(chat_id, generation_id))
    try:
        finished, _ = await asyncio.wait((work, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in finished:
            await watcher
        return await work
    except ChatGenerationStopped:
        return None
    finally:
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        try:
            async with async_session_factory() as db:
                await finish_stop(db, chat_id=chat_id, generation_id=generation_id)
        except Exception:
            logger.warning(
                "chat_stop_pending", chat_id=str(chat_id), generation_id=str(generation_id)
            )


async def _execute_generation(chat_id: uuid.UUID, generation_id: uuid.UUID) -> datetime | None:
    """
    Возвращает время повтора только если этот исполнитель перевёл чат в ожидание.
    """
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        async with work_admission():
            claimed = await db.scalar(
                sa.update(Chat)
                .where(
                    Chat.id == chat_id,
                    Chat.generation_id == generation_id,
                    sa.or_(
                        Chat.generation_status == "queued",
                        sa.and_(
                            Chat.generation_status == "awaiting_limit",
                            sa.or_(
                                Chat.generation_next_attempt_at.is_(None),
                                Chat.generation_next_attempt_at <= now,
                            ),
                        ),
                    ),
                )
                .values(
                    generation_status="running",
                    generation_started_at=now,
                    generation_next_attempt_at=None,
                )
                .returning(Chat)
            )
            await db.commit()
        if claimed is None:
            return None
        continuing = await db.scalar(
            followup_query(chat_id, generation_id)
            .where(ChatMessage.local_status == "running")
            .limit(1)
        )
        response_id = continuing.id if continuing else generation_id
        discussion = await db.get(ChatMessage, generation_id)
        is_discussion = claimed.generation_mode == "discussion"
        cutoff = discussion.received_at if discussion else None
        if discussion:
            discussion.local_status = "running"
            discussion.local_error = None
            await db.commit()
        await prepare_direct_session(db, claimed)
        await db.commit()
        user_id, prompt, previous_session, previous_account = (
            claimed.user_id,
            (
                decrypt(claimed.generation_input_encrypted)
                if claimed.generation_input_encrypted
                else claimed.generation_prompt or ""
            ),
            claimed.session_id,
            claimed.llm_account_id,
        )
    display_prompt = claimed.generation_prompt or ""
    heartbeat = asyncio.create_task(_heartbeat(chat_id, generation_id, user_id))
    workspace_resources = contextlib.AsyncExitStack()
    route = None
    session = None
    turn: asyncio.Task[Any] | None = None
    interrupted = False
    followups = ChatFollowups(chat_id, generation_id, async_session_factory)
    injection_task: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS), redis_connection() as redis:
            async with async_session_factory() as db:
                user = await db.get(User, user_id)
                if user is None:
                    raise NotFoundError("Владелец чата не найден")
                await get_chat(db, user=user, chat_id=claimed.id)
                versions = await workspace_resources.enter_async_context(
                    prepare_chat_workspace(db, redis, chat_id=chat_id)
                )
                route = await choose_chat_route(
                    db,
                    redis,
                    user=user,
                    generation_id=generation_id,
                    previous_id=previous_account,
                )
                rows = list(
                    (
                        await db.scalars(
                            context_messages_query(claimed, history_cutoff=await direct_cutoff(db))
                            .where(
                                *(
                                    [
                                        ChatMessage.received_at <= cutoff,
                                        ChatMessage.id != generation_id,
                                    ]
                                    if cutoff is not None
                                    else []
                                ),
                            )
                            .order_by(ChatMessage.received_at, ChatMessage.id)
                        )
                    ).all()
                )
                remember_direct_context(claimed, rows)
                if claimed.slack_team_id and not claimed.slack_thread_ts:
                    await db.execute(
                        sa.update(Chat)
                        .where(
                            Chat.id == chat_id,
                            Chat.generation_id == generation_id,
                        )
                        .values(session_history_expires_at=claimed.session_history_expires_at)
                    )
                    await db.commit()
                records = [
                    {
                        "repository_id": str(item.repository_id),
                        "name": item.name,
                        "commit": item.commit,
                        "path": str(chat_workdir(chat_id) / "repositories" / item.name),
                    }
                    for item in versions
                ]
                texts = await load_prompt_texts(db)
                system_prompt = (
                    claimed.session_system_prompt
                    if previous_session and claimed.session_system_prompt is not None
                    else prompt_text("system.chat", texts)
                )
                repository_ids = [version.repository_id for version in versions]
                servers = await repository_mcp_servers(db, repository_ids)
                http_configs = {
                    server.name: build_mcp_server_config(
                        server, workspace=str(session_directory(chat_id))
                    )
                    for server in servers
                }
                knowledge_sections = await section_snapshot(db, user=user)
                knowledge_args = await knowledge_mounts(db, user=user, sections=knowledge_sections)
                knowledge_dirs = [
                    f"/workspace/knowledge/{section.id}" for section in knowledge_sections
                ]
                mcp_servers: dict[str, McpServerConfig] = {
                    **http_configs,
                    "tracker-chat": build_chat_file_tools(
                        user_id=user.id, chat_id=chat_id, generation_id=generation_id
                    ),
                    "tracker-knowledge": await build_user_knowledge_tools(
                        db, user=user, sections=knowledge_sections
                    ),
                }
                header_secrets = tuple(
                    value.removeprefix("Bearer ")
                    for config in http_configs.values()
                    for value in config.get("headers", {}).values()
                )
                file_instructions = (
                    "\n\nЧтобы прикрепить файлы к черновику, используй MCP tracker-chat.attach "
                    "с путями output/… . Самостоятельно в Slack ничего не отправляй. "
                    "Отправку выполняет пользователь кнопкой."
                )
                request = (
                    _prompt(prompt, rows, records, texts, discussion=is_discussion)
                    + file_instructions
                )
                display_request = (
                    _prompt(display_prompt, rows, records, texts, discussion=is_discussion)
                    + file_instructions
                )
            async with llm_session_token(redis, generation_id) as token:
                await publish_route(redis, generation_id, route)
                cli_env, cwd, incoming, output = await build_chat_cli_env(
                    chat_id=chat_id,
                    repositories=versions,
                    session_token=token,
                    knowledge_mounts=knowledge_args,
                )
                config = chat_config_dir(chat_id)
                ensure_history_retention(str(config), days=history_retention_days())
                options = build_claude_agent_options(
                    resume_session_id=previous_session,
                    additional_system_prompt=system_prompt,
                    prompt_texts=texts,
                    cwd=str(cwd),
                    permission_mode="default",
                    mcp_servers=mcp_servers,
                    claude_config_dir=str(config),
                    enable_remote_control=False,
                    can_use_tool=output_permission(
                        output, cwd, workspace=session_directory(chat_id)
                    ),
                    add_dirs=[str(incoming), str(output), *knowledge_dirs],
                    cli_path=str(SESSION_CLI_PATH),
                    cli_env=cli_env,
                )
                options.env["TRACKER_INSTRUCTIONS_ROOT"] = str(session_directory(chat_id))
                options.tools = ["Read", "Glob", "Grep", "Write", "Edit", "Bash"]
                options.max_turns = 50
                directories = (
                    f"\nКаталог входящих вложений: {incoming}. "
                    f"Каталог выходных файлов: {output}. "
                    "Пути вложений в истории относительны каталогу артефактов чата."
                )

                request += directories
                display_request += directories
                if discussion:
                    async with async_session_factory() as db:
                        await db.execute(
                            sa.update(ChatMessage)
                            .where(ChatMessage.id == generation_id, ChatMessage.chat_id == chat_id)
                            .values(rendered_prompt=display_request)
                        )
                        await db.commit()

                async def rate_limit(info: RateLimitInfo) -> None:
                    if info.status != "rejected" or route is None:
                        return
                    reset = (
                        datetime.fromtimestamp(info.resets_at, tz=UTC) if info.resets_at else None
                    )
                    async with async_session_factory() as db:
                        await mark_account_rate_limited(db, route.account_id, resets_at=reset)

                activity = ChatActivityPublisher(
                    redis,
                    chat_id=chat_id,
                    generation_id=generation_id,
                    secrets=(*header_secrets, token),
                )
                async with async_session_factory() as db:
                    configured_secrets = await activity_secrets(db, user_id)
                failure_secrets = (*activity.secrets, *configured_secrets)
                retries = 0
                turn_request = request
                current_request = request
                rejected_accounts: set[uuid.UUID] = set()
                while True:
                    # Маршрут виден UI до первого ответа и сразу после смены аккаунта.
                    async with async_session_factory() as db:
                        routed = await db.scalar(
                            sa.update(Chat)
                            .where(
                                Chat.id == chat_id,
                                Chat.generation_id == generation_id,
                                Chat.generation_status == "running",
                            )
                            .values(llm_account_id=route.account_id)
                            .returning(Chat.id)
                        )
                        await db.commit()
                        if routed is None:
                            raise RuntimeError("Сессия чата больше не принадлежит этому воркеру")
                    if session is None:
                        session = ClaudeCodeSession(
                            client=TrackerSdkClient(options=options),
                            on_rate_limit=rate_limit,
                            on_activity=activity,
                            on_usage=UsageRecorder(chat_message_id=generation_id),
                            injection_observer=followups,
                            handoff_context=request,
                            required_mcp_servers=("tracker-knowledge", "tracker-chat"),
                        )
                        await session.connect()
                    if heartbeat.done():
                        heartbeat.result()
                    turn = asyncio.create_task(
                        session.send_and_collect_text(turn_request, route=route)
                    )
                    injection_task = asyncio.create_task(followups.watch(session))
                    try:
                        done, _ = await asyncio.wait(
                            (turn, injection_task), return_when=asyncio.FIRST_COMPLETED
                        )
                        if injection_task in done:
                            injection_task.result()
                        result = await turn
                    finally:
                        injection_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await injection_task
                        await activity.drain()
                    await followups.reconcile(session)
                    if not result.is_error and result.text.strip():
                        async with async_session_factory() as db:
                            current = await db.scalar(
                                sa.select(Chat)
                                .where(
                                    Chat.id == chat_id,
                                    Chat.generation_id == generation_id,
                                    Chat.generation_status == "running",
                                )
                                .with_for_update()
                                .execution_options(populate_existing=True)
                            )
                            if current is None:
                                raise ChatGenerationStopped()
                            await db.execute(
                                sa.update(ChatMessage)
                                .where(
                                    ChatMessage.id == response_id,
                                    ChatMessage.chat_id == chat_id,
                                )
                                .values(
                                    content=result.text,
                                    local_status="running"
                                    if response_id == generation_id
                                    else "idle",
                                    local_error=None,
                                    local_input_encrypted=None,
                                )
                            )
                            pending = await followups.next_turn(db)
                            if pending is not None:
                                response_id = pending.id
                                turn_request = decrypt(pending.local_input_encrypted or "")
                                current_request = turn_request
                                current.generation_input_encrypted = pending.local_input_encrypted
                                current.generation_prompt = pending.rendered_prompt
                                current.session_id = result.session_id
                                await db.commit()
                                retries = 0
                                continue
                            # Chat locked: a late followup either precedes this commit or gets 409.
                            if not is_discussion and (
                                not current.draft.strip()
                                or current.generation_draft_snapshot is None
                                or current.draft == current.generation_draft_snapshot
                            ):
                                current.draft = result.text
                            current.session_id = result.session_id
                            current.session_system_prompt = system_prompt
                            current.llm_account_id = route.account_id
                            current.response_completed_at = datetime.now(UTC)
                            current.unread_at = max(
                                current.unread_at or current.response_completed_at,
                                current.response_completed_at,
                            )
                            current.generation_status = "idle"
                            current.generation_error = None
                            current.generation_started_at = None
                            current.generation_prompt = None
                            current.generation_input_encrypted = None
                            current.generation_draft_snapshot = None
                            current.repository_versions = records
                            await db.execute(
                                sa.update(ChatMessage)
                                .where(
                                    ChatMessage.id == generation_id,
                                    ChatMessage.chat_id == chat_id,
                                )
                                .values(local_status="idle", local_error=None)
                            )
                            await db.execute(
                                sa.update(ChatMessage)
                                .where(
                                    ChatMessage.chat_id == chat_id,
                                    ChatMessage.parent_generation_id == generation_id,
                                )
                                .values(local_input_encrypted=None)
                            )
                            await db.commit()
                        break
                    if result.assistant_error not in ACCOUNT_ROUTE_ERRORS:
                        message = generation_failure(result, secrets=failure_secrets)
                        retryable = result.assistant_error in RETRYABLE_ERRORS
                        if retryable and retries < len(RETRY_DELAYS):
                            delay = RETRY_DELAYS[retries]
                            retries += 1
                            reason = (
                                "модель перегружена"
                                if result.assistant_error == "server_overloaded"
                                else "сбой сервиса модели"
                            )
                            await activity(
                                {
                                    "kind": "status",
                                    "event_id": str(uuid.uuid4()),
                                    "summary": (
                                        f"Повтор {retries} из {len(RETRY_DELAYS)} "
                                        f"через {delay} с — {reason}"
                                    ),
                                    "details": message,
                                }
                            )
                            await activity.drain()
                            await asyncio.sleep(delay)
                            # Продолжаем тот же контекст, не запускаем исходный запрос заново.
                            turn_request = (
                                "Продолжи выполнение предыдущего запроса после временного сбоя "
                                "провайдера. Сначала учти уже полученные результаты инструментов; "
                                "не повторяй выполненные изменения или отправки. "
                                "Сформируй итоговый ответ на исходный запрос."
                            )
                            await activity(
                                {
                                    "kind": "status",
                                    "event_id": str(uuid.uuid4()),
                                    "summary": (
                                        f"Выполняется повтор {retries} из {len(RETRY_DELAYS)}"
                                    ),
                                }
                            )
                            continue
                        if retryable:
                            message = f"Автоматические повторы исчерпаны ({retries}).\n{message}"
                        await activity(
                            {
                                "kind": "status",
                                "event_id": str(uuid.uuid4()),
                                "summary": "Не удалось сформировать ответ",
                                "details": message,
                                "status": "failed",
                            }
                        )
                        await activity.drain()
                        raise ExternalServiceError(message, is_transient=retryable)
                    rejected_accounts.add(route.account_id)
                    async with async_session_factory() as db:
                        if result.assistant_error == AUTHENTICATION_FAILED:
                            await require_login(db, route.account_id)
                        else:
                            await mark_account_rate_limited(db, route.account_id, resets_at=None)
                    # Сначала закрываем старый CLI, затем меняем маршрут его токена.
                    await session.disconnect()
                    session = None
                    turn_request = current_request
                    async with async_session_factory() as db:
                        accepted = list(
                            await db.scalars(
                                followup_query(chat_id, generation_id)
                                .where(ChatMessage.local_status == "injected")
                                .order_by(ChatMessage.received_at, ChatMessage.id)
                            )
                        )
                    if accepted:
                        turn_request += "\nУже принятые уточнения пользователя:\n" + "\n".join(
                            decrypt(item.local_input_encrypted or "") for item in accepted
                        )
                    route = await _switch_account(
                        redis=redis,
                        user_id=user_id,
                        generation_id=generation_id,
                        rejected_accounts=rejected_accounts,
                    )
                    logger.info(
                        ACCOUNT_SWITCHED_EVENT,
                        chat_id=str(chat_id),
                        generation_id=str(generation_id),
                        account_id=str(route.account_id),
                    )
    except LlmLimitWaitError as exc:
        retry_at = min(exc.until, datetime.now(UTC) + timedelta(seconds=LIMIT_RECHECK_SECONDS))
        async with async_session_factory() as db:
            changed = await db.scalar(
                sa.update(Chat)
                .where(
                    Chat.id == chat_id,
                    Chat.generation_id == generation_id,
                    Chat.generation_status == "running",
                )
                .values(
                    generation_status="awaiting_limit",
                    generation_next_attempt_at=retry_at,
                    generation_started_at=None,
                    generation_error="Ожидание доступного лимита LLM",
                )
                .returning(Chat.id)
            )
            if changed is not None:
                await db.execute(
                    sa.update(ChatMessage)
                    .where(ChatMessage.id == generation_id)
                    .values(local_status="awaiting_limit", local_error=None)
                )
            await db.commit()
        return retry_at if changed is not None else None
    except Exception as exc:
        logger.exception(
            "chat_generation_failed", chat_id=str(chat_id), generation_id=str(generation_id)
        )
        from services.disk_monitor import disk_error_message

        message = disk_error_message(exc) or (
            exc.message
            if isinstance(
                exc, (ConflictError, ExternalServiceError, NotFoundError, ValidationError)
            )
            else "Не удалось сформировать ответ; проверьте состояние репозиториев и LLM"
        )
        async with async_session_factory() as db:
            failed = await db.scalar(
                sa.update(Chat)
                .where(
                    Chat.id == chat_id,
                    Chat.generation_id == generation_id,
                    Chat.generation_status == "running",
                )
                .values(
                    generation_status="failed", generation_error=message, generation_started_at=None
                )
                .returning(Chat.id)
            )
            if failed is not None:
                await db.execute(
                    sa.update(ChatMessage)
                    .where(ChatMessage.id == generation_id)
                    .values(local_status="failed", local_error=message)
                )
            if failed is not None:
                await settle_followups(
                    db, chat_id=chat_id, generation_id=generation_id, status="failed", error=message
                )
            await db.commit()
    except asyncio.CancelledError:
        interrupted = True
        raise
    finally:
        if turn is not None and not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await turn
        if session is not None:
            if interrupted:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(10):
                        await session.abort_turn()
            with contextlib.suppress(Exception):
                async with asyncio.timeout(10):
                    await session.disconnect()
        await workspace_resources.aclose()
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await heartbeat
        async with redis_connection() as redis:
            await redis.delete(reservation_key(user_id, generation_id))
    return None
