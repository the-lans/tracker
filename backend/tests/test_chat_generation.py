"""
Генерация: сохранность черновика, фиксация версии и продолжение сессии.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from clients.host_tools import definitions as tool_definitions
from db.models.agent_prompts import AgentPromptOverride
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.enums import McpAuthType, McpIsolationMode, ReasoningEffort
from db.models.knowledge import KnowledgeSection
from db.models.mcp import McpServer
from db.models.repositories import Template, TemplateMcpServer
from db.models.users import User
from prompts.catalog import prompt_text
from services import chat_generation, chat_generation_control, docker_mounts, knowledge_agent
from services.chat_followups import followup_query, queue_followup
from services.chat_paths import session_directory
from services.chat_workspace import RepositoryVersion
from services.chats import create_chat, list_messages, save_draft
from services.chats import reset_context as reset_chat_context
from services.ci_turn_gate import reservation_key
from services.crypto import encrypt
from services.errors import ServiceUnavailableError, ValidationError
from services.llm_account_choice import LlmLimitWaitError
from services.llm_routing import TurnRoute
from services.maintenance import MAINTENANCE_KEY
from tasks import chat_generation as task
from tests.factories import make_llm_account, make_repository
from tests.test_deploy_sessions import _deploy
from tests.test_plan_mode import _non_closing_session_factory


async def test_worker_leaves_queued_generation_during_deployment(
    redis_client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:

    @asynccontextmanager
    async def connection() -> AsyncIterator[Redis]:
        yield redis_client

    called = False

    async def execute(*args: Any) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(task, "redis_connection", connection)
    monkeypatch.setattr(task, "execute_generation", execute)
    await redis_client.set(MAINTENANCE_KEY, "1")
    try:
        await task._generate(uuid.uuid4(), uuid.uuid4())
        assert not called
    finally:
        await redis_client.delete(MAINTENANCE_KEY)


async def test_generation_claim_stays_queued_if_deployment_starts(
    db_session: AsyncSession,
    current_user: User,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Тест",
        generation_id=uuid.uuid4(),
        generation_status="queued",
    )
    db_session.add(chat)
    await db_session.commit()
    monkeypatch.setattr(
        chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
    )

    async def deployment_started(*args: Any) -> None:
        await redis_client.set(MAINTENANCE_KEY, "1")
        assert chat.generation_id is not None
        with pytest.raises(ServiceUnavailableError):
            await chat_generation.execute_generation(chat.id, chat.generation_id)
        raise ServiceUnavailableError("Обслуживание")

    monkeypatch.setattr(task, "execute_generation", deployment_started)
    try:
        assert chat.generation_id is not None
        await task._generate(chat.id, chat.generation_id)
        await db_session.refresh(chat)
        assert chat.generation_status == "queued"
    finally:
        await redis_client.delete(MAINTENANCE_KEY)


@pytest.mark.parametrize("state", ["running", "stopping"])
async def test_deployment_counts_running_chat_generations(
    db_session: AsyncSession, current_user: User, state: str
) -> None:

    before = (await _deploy.deployment_state(db_session)).blockers
    chat = Chat(id=uuid.uuid4(), user_id=current_user.id, title="Тест", generation_status=state)
    db_session.add(chat)
    await db_session.flush()
    assert (await _deploy.deployment_state(db_session)).blockers == before + 1
    chat.generation_status = "queued"
    await db_session.flush()
    assert (await _deploy.deployment_state(db_session)).blockers == before


async def test_write_permissions_are_limited_to_output(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    callback = chat_generation.output_permission(output, tmp_path)
    assert isinstance(
        await callback("Write", {"file_path": str(output / "answer.txt")}, ToolPermissionContext()),
        PermissionResultAllow,
    )
    assert isinstance(
        await callback("Write", {"file_path": str(tmp_path / "repo.py")}, ToolPermissionContext()),
        PermissionResultDeny,
    )
    assert isinstance(
        await callback("Bash", {"command": "echo x"}, ToolPermissionContext()),
        PermissionResultAllow,
    )


async def test_limit_wait_preserves_draft_and_schedules_retry(
    db_session: AsyncSession,
    current_user: User,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation_id = uuid.uuid4()
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Тред",
        draft="Старый ответ",
        generation_id=generation_id,
        generation_status="queued",
        generation_prompt="Ответь",
    )
    db_session.add(chat)
    await db_session.commit()
    monkeypatch.setattr(
        chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
    )

    @asynccontextmanager
    async def connection() -> AsyncIterator[Redis]:
        yield redis_client

    async def heartbeat(*args: Any) -> None:
        await asyncio.Event().wait()

    @asynccontextmanager
    async def workspace(*args: Any, **kwargs: Any) -> AsyncIterator[list[RepositoryVersion]]:
        yield []

    async def route(*args: Any, **kwargs: Any) -> None:
        raise LlmLimitWaitError(datetime.now(UTC) + timedelta(minutes=5))

    monkeypatch.setattr(chat_generation, "redis_connection", connection)
    monkeypatch.setattr(chat_generation, "_heartbeat", heartbeat)
    monkeypatch.setattr(chat_generation, "prepare_chat_workspace", workspace)
    monkeypatch.setattr(chat_generation, "choose_chat_route", route)
    retry = await chat_generation.execute_generation(chat.id, generation_id)
    await db_session.refresh(chat)
    assert retry is not None and retry == chat.generation_next_attempt_at
    assert chat.generation_status == "awaiting_limit" and chat.draft == "Старый ответ"


async def _check_generation(
    *,
    prompt: str,
    fails: bool,
    overridden: bool,
    discussion: bool,
    reset_context: bool,
    fresh_session: bool,
    tmp_path: Path,
    db_session: AsyncSession,
    current_user: User,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
    slack_direct: bool = False,
    account_error: str | None = None,
    failover_outcome: str = "success",
    with_mcp: bool = False,
    newer_unread: bool = False,
    with_knowledge: bool = False,
    provider_error: str | None = None,
    error_turns: int = 0,
    stop_stage: str | None = None,
    followup_case: str | None = None,
) -> None:
    account = await make_llm_account(db_session, owner_id=current_user.id)
    backup = await make_llm_account(db_session, owner_id=current_user.id) if account_error else None
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Тред",
        slack_team_id="T1" if slack_direct else None,
        slack_channel_id="D1" if slack_direct else None,
        slack_thread_ts="" if slack_direct else None,
        session_history_days=15 if slack_direct else None,
        draft="Старый ответ",
        session_id=None if fresh_session else "old-session",
        session_system_prompt=None if fresh_session else "Правила исходной сессии",
    )
    db_session.add(chat)
    await db_session.commit()
    if reset_context:
        db_session.add(
            ChatMessage(
                chat_id=chat.id,
                author="U2",
                content="Забытый контекст",
                slack_ts="1577836800.000001",
                created_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )
        await db_session.flush()
        db_session.add(ChatMessage(chat_id=chat.id, author="U2", content="Последний вопрос"))
        await db_session.commit()
        await reset_chat_context(db_session, user=current_user, chat_id=chat.id)
    generation_id = uuid.uuid4()
    newer_generation_id = uuid.uuid4()
    newer_reservation = reservation_key(current_user.id, newer_generation_id)
    await redis_client.set(newer_reservation, str(account.id))
    chat.generation_id = generation_id
    chat.generation_status = "queued"
    chat.generation_prompt = prompt
    chat.generation_draft_snapshot = chat.draft
    db_session.add(ChatMessage(id=uuid.uuid4(), chat_id=chat.id, author="U2", content="Где код?"))
    await db_session.commit()
    if discussion:
        chat.generation_mode = "discussion"
    db_session.add(
        ChatMessage(
            id=generation_id,
            chat_id=chat.id,
            author=current_user.email,
            content="",
            local_prompt=prompt or "Объясни код",
            local_status="queued",
        )
    )
    await db_session.commit()
    if overridden:
        db_session.add(
            AgentPromptOverride(
                key="message.chat_discussion" if discussion else "message.chat_reply",
                revision=1,
                updated_by=current_user.id,
                text=(
                    "Особые правила ответа. {repository_versions} "
                    "{message_history} {user_instructions}"
                ),
            )
        )
        await db_session.commit()
    if overridden:
        db_session.add(
            AgentPromptOverride(
                key="system.chat",
                revision=1,
                updated_by=current_user.id,
                text="Новые стартовые правила чата",
            )
        )
        await db_session.commit()
    secret_snapshot = discussion and bool(prompt) and not overridden
    if secret_snapshot:
        chat.generation_input_encrypted = encrypt("Ответь SECRET_RUNTIME")
        chat.generation_prompt = "Ответь ••••••"
        await db_session.commit()
    latest_unread = datetime.now(UTC) + timedelta(minutes=1)
    if newer_unread:
        chat.unread_at = latest_unread
        await db_session.commit()
    repository_id = uuid.uuid4()
    if with_mcp:
        repository = await make_repository(db_session, name="service")
        repository_id = repository.id
        template = Template(name="MCP для чата", files={}, created_by=current_user.id)
        server = McpServer(
            name="cluster",
            url="https://mcp.example/cluster",
            auth_type=McpAuthType.NONE,
            auth_config_encrypted=encrypt(""),
            has_stateful_resource=True,
            isolation_mode=McpIsolationMode.PER_TASK_DATA_DIR,
            isolation_path_template="{{task.repos_path}}/mcp/{{mcp_server.name}}",
        )
        db_session.add_all([template, server])
        await db_session.flush()
        repository.default_template_id = template.id
        db_session.add(TemplateMcpServer(template_id=template.id, mcp_server_id=server.id))
        await db_session.commit()
    section = None
    if with_knowledge:
        monkeypatch.setenv("TRACKER_KNOWLEDGE_ROOT", str(tmp_path / "knowledge"))
        section = KnowledgeSection(
            name="Правила переписки",
            user_read=True,
            user_write=True,
            created_by=current_user.id,
        )
        db_session.add(section)
        await db_session.commit()
        monkeypatch.setattr(
            knowledge_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )

        async def host_mount(root: Path) -> None:
            return None

        monkeypatch.setattr(docker_mounts, "resolve_root_mount", host_mount)
    observed: dict[str, Any] = {}
    stop_signal = asyncio.Event()
    monkeypatch.setattr(
        chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
    )

    @asynccontextmanager
    async def redis_connection() -> AsyncIterator[Redis]:
        yield redis_client

    @asynccontextmanager
    async def token(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        observed["token_id"] = args[1]
        yield "session-token"

    async def heartbeat(*args: Any) -> None:
        await asyncio.Event().wait()

    @asynccontextmanager
    async def workspace(*args: Any, **kwargs: Any) -> AsyncIterator[list[RepositoryVersion]]:
        if discussion:
            # Even delayed Slack events with an old source timestamp append after the discussion.
            db_session.add(
                ChatMessage(
                    chat_id=chat.id,
                    author="U2",
                    content="Новое сообщение во время генерации",
                    slack_ts="1.000001",
                    created_at=datetime(2020, 1, 1, tzinfo=UTC),
                )
            )
            await db_session.commit()
        observed["workspace_open"] = True
        try:
            if stop_stage == "prepare":
                await chat_generation_control.request_stop(
                    db_session, user=current_user, chat_id=chat.id, generation_id=generation_id
                )
                stop_signal.set()
                await asyncio.Event().wait()
            yield [RepositoryVersion(repository_id, "service", "abc123")]
        finally:
            if stop_stage != "prepare":
                assert observed.get("disconnected")
            observed["workspace_open"] = False

    async def route(*args: Any, **kwargs: Any) -> TurnRoute:
        observed["route_calls"] = observed.get("route_calls", 0) + 1
        if account_error and observed["route_calls"] > 1:
            assert observed["disconnected"]
            if failover_outcome == "wait":
                raise LlmLimitWaitError(datetime.now(UTC) + timedelta(minutes=5))
            if failover_outcome == "unavailable":
                raise ValidationError("Нет доступного LLM-аккаунта с моделью для чата")
        selected = (
            backup
            if failover_outcome != "same" and backup is not None and observed["route_calls"] > 1
            else account
        )
        return TurnRoute(selected.id, "prefix", "model", ReasoningEffort.LOW, ReasoningEffort.LOW)

    async def cli_env(**kwargs: Any) -> tuple[dict[str, str], Path, Path, Path]:
        if section is not None:
            assert any(
                f"/workspace/knowledge/{section.id}" in arg
                and (arg.endswith(",readonly") or arg.endswith(":ro"))
                for arg in kwargs["knowledge_mounts"]
            )
        return {}, tmp_path, tmp_path, tmp_path

    async def publish(*args: Any) -> None:
        observed["route_id"] = args[1]
        return None

    class FakeSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            observed["sessions"] = observed.get("sessions", 0) + 1
            self.observer = kwargs.get("injection_observer")
            self.injected = asyncio.Event()

        async def connect(self) -> None:
            pass

        async def send_and_collect_text(
            self, prompt: str, *, route: TurnRoute | None = None
        ) -> Any:
            assert route is not None
            current = await db_session.get(Chat, chat.id, populate_existing=True)
            assert current is not None and current.generation_status == "running"
            # Даже первый ответ и переключение аккаунта видны до результата модели.
            assert current.llm_account_id == route.account_id
            if followup_case:
                observed["followup_turns"] = observed.get("followup_turns", 0) + 1
                if observed["followup_turns"] == 1:
                    if followup_case in ("edited", "cleared", "whitespace"):
                        edited = {"edited": "Моя правка", "cleared": "", "whitespace": "  \n "}[
                            followup_case
                        ]
                        await save_draft(db=db_session, chat=current, draft=edited)
                    else:
                        await queue_followup(
                            db_session,
                            user=current_user,
                            chat_id=chat.id,
                            generation_id=generation_id,
                            prompt="Дополнение",
                        )
                    if followup_case in ("injected", "returned", "unknown"):
                        await asyncio.wait_for(self.injected.wait(), timeout=3)
                else:
                    assert prompt == "Дополнение"
                return SimpleNamespace(
                    is_error=False,
                    text="Ответ " + str(observed["followup_turns"]),
                    session_id="new-session",
                )
            if stop_stage == "turn":
                observed["turns"] = observed.get("turns", 0) + 1
                await chat_generation_control.request_stop(
                    db_session, user=current_user, chat_id=chat.id, generation_id=generation_id
                )
                stop_signal.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    observed["turn_cancelled"] = True
            if provider_error:
                observed.setdefault("prompts", []).append(prompt)
                observed["turns"] = observed.get("turns", 0) + 1
                if observed["turns"] <= error_turns:
                    return SimpleNamespace(
                        is_error=True,
                        text="",
                        assistant_error=provider_error,
                        result=SimpleNamespace(
                            errors=None,
                            api_error_status=503,
                            result="Selected model is at capacity. token=hidden-token",
                        ),
                    )
                return SimpleNamespace(is_error=False, text="Новый ответ", session_id="new-session")
            observed["prompt"] = prompt
            if section is not None:
                tools = {
                    item.name: item
                    for item in tool_definitions(observed["mcp_servers"]["tracker-knowledge"])
                }
                result = await tools["write"].handler(
                    {
                        "section_id": str(section.id),
                        "path": "chat-rule.md",
                        "content": "Правило из чата",
                        "expected_version": 0,
                    }
                )
                assert not result.get("is_error"), result
            if not discussion and not overridden:
                # Правило передаётся и при resume с прежним системным промптом.
                assert "Slack mrkdwn: *жирный*, _курсив_" in prompt
                assert "Не используй Markdown **жирный**" in prompt
                assert "Сохраняй Slack-упоминания" in prompt
            if not overridden:
                assert "через MCP tracker-knowledge" in prompt
                assert "не заявляй о сохранении без успешного результата" in prompt
            observed["turns"] = observed.get("turns", 0) + 1
            if account_error and observed["turns"] == 1:
                return SimpleNamespace(is_error=True, text="", assistant_error=account_error)
            if fails:
                raise RuntimeError("failure")
            return SimpleNamespace(is_error=False, text="Новый ответ", session_id="new-session")

        def injection_refusal(self) -> str | None:
            return None if followup_case in ("injected", "returned", "unknown") else "no_turn"

        async def inject_prompt(self, text: str, message_id: str) -> None:
            assert text == "Дополнение"
            observed["injections"] = observed.get("injections", 0) + 1
            self.identity = message_id
            if followup_case == "injected":
                assert self.observer is not None
                await self.observer.taken(message_id)
            self.injected.set()

        async def reconcile_injections(self, identities: set[str]) -> bool:
            assert identities == {self.identity}
            if followup_case == "returned":
                assert self.observer is not None
                await self.observer.returned(self.identity)
            return followup_case != "unknown"

        async def abort_turn(self) -> None:
            observed["aborted"] = True

        async def disconnect(self) -> None:
            assert observed["workspace_open"]
            observed["disconnected"] = True

    def options(**kwargs: Any) -> Any:
        observed["mcp_servers"] = kwargs["mcp_servers"]
        assert "tracker-knowledge" in kwargs["mcp_servers"]
        if section is not None:
            assert f"/workspace/knowledge/{section.id}" in kwargs["add_dirs"]
        observed["resume"] = kwargs["resume_session_id"]
        observed["system"] = kwargs["additional_system_prompt"]
        return SimpleNamespace(tools=None, max_turns=None, env={})

    monkeypatch.setattr(chat_generation, "redis_connection", redis_connection)
    monkeypatch.setattr(chat_generation, "llm_session_token", token)
    monkeypatch.setattr(chat_generation, "_heartbeat", heartbeat)
    monkeypatch.setattr(chat_generation, "prepare_chat_workspace", workspace)
    monkeypatch.setattr(chat_generation, "choose_chat_route", route)
    monkeypatch.setattr(chat_generation, "build_chat_cli_env", cli_env)
    monkeypatch.setattr(chat_generation, "publish_route", publish)
    monkeypatch.setattr(chat_generation, "ClaudeCodeSession", FakeSession)
    monkeypatch.setattr(chat_generation, "TrackerSdkClient", lambda **kwargs: None)
    monkeypatch.setattr(chat_generation, "build_claude_agent_options", options)
    monkeypatch.setattr(chat_generation, "chat_config_dir", lambda _: tmp_path)
    monkeypatch.setattr(chat_generation, "ensure_history_retention", lambda *args, **kwargs: None)
    events: list[dict[str, Any]] = []
    if provider_error:

        class Publisher:
            secrets = ("hidden-token",)

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __call__(self, event: dict[str, Any]) -> None:
                events.append(event)
                if stop_stage == "retry" and event["summary"].startswith("Повтор "):
                    await chat_generation_control.request_stop(
                        db_session, user=current_user, chat_id=chat.id, generation_id=generation_id
                    )
                    stop_signal.set()

            async def drain(self) -> None:
                pass

        monkeypatch.setattr(chat_generation, "ChatActivityPublisher", Publisher)
        monkeypatch.setattr(chat_generation, "RETRY_DELAYS", (60, 60) if stop_stage else (0, 0))
    if stop_stage:

        async def watch_stop(*args: Any) -> None:
            await stop_signal.wait()
            raise chat_generation_control.ChatGenerationStopped

        monkeypatch.setattr(chat_generation, "_watch_stop", watch_stop)
        monkeypatch.setattr(chat_generation_control, "run_docker", AsyncMock(return_value=""))
    retry_at = await chat_generation.execute_generation(chat.id, generation_id)
    await db_session.refresh(chat)
    if followup_case:
        items = list(await db_session.scalars(followup_query(chat.id, generation_id)))
        if followup_case in ("edited", "cleared", "whitespace"):
            assert not items
            expected = (
                "Моя правка"
                if followup_case == "edited"
                else (
                    {"cleared": "", "whitespace": "  \n "}[followup_case]
                    if discussion
                    else "Ответ 1"
                )
            )
            assert chat.draft == expected
        else:
            assert len(items) == 1
            item = items[0]
            if followup_case == "unknown":
                assert chat.generation_status == "failed"
                assert "подтвердить доставку" in (chat.generation_error or "")
                assert observed["followup_turns"] == 1
                assert item.local_status == "failed"
            else:
                assert chat.generation_status == "idle"
                assert observed["sessions"] == 1
                assert observed["followup_turns"] == (1 if followup_case == "injected" else 2)
                assert item.local_status == ("injected" if followup_case == "injected" else "idle")
                assert item.local_input_encrypted is None
        assert observed["disconnected"] and not observed["workspace_open"]
        await redis_client.delete(newer_reservation)
        return
    if stop_stage:
        assert retry_at is None
        assert chat.generation_status == "stopped"
        assert chat.draft == "Старый ответ"
        assert not observed["workspace_open"]
        if stop_stage != "prepare":
            assert observed["aborted"] and observed["disconnected"]
            assert observed["turns"] == 1
        if stop_stage == "turn":
            assert observed["turn_cancelled"]
        if discussion:
            row = await db_session.get(ChatMessage, generation_id, populate_existing=True)
            assert row is not None and row.local_status == "stopped" and row.local_error is None
        assert await redis_client.get(reservation_key(current_user.id, generation_id)) is None
        await redis_client.delete(newer_reservation)
        return
    if provider_error:
        retryable = provider_error in {"server_error", "server_overloaded"}
        calls = min(error_turns + 1, 3) if retryable else 1
        failed = error_turns >= calls
        assert observed["turns"] == calls
        assert observed["route_calls"] == 1
        assert observed["sessions"] == 1
        assert chat.generation_status == ("failed" if failed else "idle")
        assert chat.draft == ("Старый ответ" if failed or discussion else "Новый ответ")
        assert len([e for e in events if e["summary"].startswith("Повтор ")]) == calls - 1
        assert (
            len([e for e in events if e["summary"].startswith("Выполняется повтор")]) == calls - 1
        )
        for retry_prompt in observed["prompts"][1:]:
            assert "не повторяй выполненные изменения или отправки" in retry_prompt
        if failed:
            assert provider_error in (chat.generation_error or "")
            assert "Selected model is at capacity" in (chat.generation_error or "")
            assert "hidden-token" not in (chat.generation_error or "")
            assert "HTTP: 503" in (chat.generation_error or "")
            assert ("повторы исчерпаны" in (chat.generation_error or "")) is retryable
        if discussion:
            row = await db_session.get(ChatMessage, generation_id, populate_existing=True)
            assert row is not None
            assert row.local_status == ("failed" if failed else "idle")
            assert row.local_error == (chat.generation_error if failed else None)
        assert observed["disconnected"] and not observed["workspace_open"]
        assert await redis_client.get(reservation_key(current_user.id, generation_id)) is None
        await redis_client.delete(newer_reservation)
        return
    if newer_unread:
        assert chat.unread_at == latest_unread
        assert chat.response_completed_at is not None and chat.response_completed_at < latest_unread
    if with_mcp:
        config = observed["mcp_servers"]["cluster"]
        assert config["url"] == "https://mcp.example/cluster"
        assert (
            config["headers"]["X-Tracker-Isolation-Path"]
            == f"{session_directory(chat.id)}/mcp/cluster"
        )
    if failover_outcome != "success":
        waiting = failover_outcome == "wait"
        assert (retry_at is not None) is waiting
        assert chat.generation_status == ("awaiting_limit" if waiting else "failed")
        assert chat.draft == "Старый ответ"
        assert chat.generation_id == generation_id
        assert chat.generation_input_encrypted is not None
        assert observed["turns"] == 1
        row = await db_session.get(ChatMessage, generation_id, populate_existing=True)
        assert row is not None
        assert row.local_status == ("awaiting_limit" if waiting else "failed")
        assert observed["workspace_open"] is False
        assert await redis_client.get(reservation_key(current_user.id, generation_id)) is None
        return
    assert retry_at is None
    if section is not None:
        assert (tmp_path / "knowledge/views" / str(section.id) / "chat-rule.md").read_text() == (
            "Правило из чата"
        )
    assert observed["resume"] == (None if reset_context or fresh_session else "old-session")
    if slack_direct:
        assert chat.session_history_days == 15
        assert chat.session_history_expires_at is not None
        assert chat.session_history_expires_at > datetime.now(UTC)
    assert observed["workspace_open"] is False
    if backup is not None:
        await db_session.refresh(account)
        assert account.status.value == (
            "login_required" if account_error == "authentication_failed" else "rate_limited"
        )
        assert observed["turns"] == 2
        assert chat.llm_account_id == backup.id
    expected_system = (
        ("Новые стартовые правила чата" if overridden else prompt_text("system.chat"))
        if reset_context or fresh_session
        else "Правила исходной сессии"
    )
    assert observed["system"] == expected_system
    assert expected_system not in observed["prompt"]
    if not fails:
        assert chat.session_system_prompt == expected_system
    assert "Забытый контекст" not in observed["prompt"]
    assert ("Последний вопрос" in observed["prompt"]) == reset_context
    assert observed["token_id"] == generation_id and observed["route_id"] == generation_id
    assert await redis_client.get(newer_reservation) is not None
    await redis_client.delete(newer_reservation)
    assert "Где код?" in observed["prompt"] and "abc123" in observed["prompt"]
    assert ("Особые правила ответа." in observed["prompt"]) == overridden
    if discussion:
        row = await db_session.get(ChatMessage, generation_id, populate_existing=True)
        assert row is not None
        assert row.local_status == ("failed" if fails else "idle")
        if secret_snapshot:
            assert "SECRET_RUNTIME" in observed["prompt"]
            assert "SECRET_RUNTIME" not in (row.rendered_prompt or "")
            assert "••••••" in (row.rendered_prompt or "")
        else:
            assert row.rendered_prompt == observed["prompt"]
        assert "Новое сообщение во время генерации" not in observed["prompt"]
        assert chat.draft == "Старый ответ"
        if not fails:
            assert row.content == "Новый ответ"

            timeline = await list_messages(db_session, chat=chat)
            if slack_direct:
                assert timeline[-1].id == generation_id
            else:
                assert timeline[-2].id == generation_id
                assert timeline[-1].content == "Новое сообщение во время генерации"
            next_prompt = chat_generation._prompt("Что изменилось?", timeline, [])
            assert ("Новое сообщение во время генерации" in next_prompt) != slack_direct
            assert (prompt or "Объясни код") in next_prompt
    if fails:
        assert chat.generation_status == "failed" and chat.draft == "Старый ответ"
    else:
        assert chat.generation_status == "idle"
        assert chat.draft == ("Старый ответ" if discussion else "Новый ответ")
        assert (
            chat.session_id == "new-session" and chat.repository_versions[0]["commit"] == "abc123"
        )


@pytest.mark.parametrize("prompt", ["", "   ", "Ответь кратко"])
def test_generation_instruction_includes_context_with_optional_prompt(prompt: str) -> None:
    message = ChatMessage(
        author="Собеседник", content="Когда релиз?", attachments=[], deleted=False
    )
    result = chat_generation._prompt(prompt, [message], [])
    assert "Когда релиз?" in result and "по контексту переписки" in result
    assert ("Дополнительные указания пользователя:" in result) == bool(prompt.strip())
    if prompt.strip():
        assert prompt.strip() in result


async def test_lost_worker_marks_local_discussion_failed(
    db_session: AsyncSession, current_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:

    created = await create_chat(db_session, user=current_user, title="Обсуждение")
    chat = await chat_generation.queue_generation(
        db_session,
        user=current_user,
        chat_id=created.id,
        prompt="Вопрос",
        mode="discussion",
    )
    chat.generation_status = "running"
    chat.generation_started_at = datetime.now(UTC) - timedelta(minutes=5)
    row = (await list_messages(db_session, chat=chat))[0]
    row.local_status = "running"
    await db_session.commit()
    monkeypatch.setattr(task, "async_session_factory", _non_closing_session_factory(db_session))
    await task.recover_chat_generations()
    await db_session.refresh(row)
    await db_session.refresh(chat)
    assert row.local_status == "failed" and row.local_error
    assert chat.generation_status == "failed" and chat.draft == ""


GenerationCheck = Callable[..., Awaitable[None]]


@pytest.fixture
def generation_check(
    tmp_path: Path,
    db_session: AsyncSession,
    current_user: User,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> GenerationCheck:
    return partial(
        _check_generation,
        tmp_path=tmp_path,
        db_session=db_session,
        current_user=current_user,
        redis_client=redis_client,
        monkeypatch=monkeypatch,
    )


class TestChatGeneration:
    @pytest.mark.parametrize("slack_direct", [False, True])
    @pytest.mark.parametrize("prompt", ["", "Ответь"])
    @pytest.mark.parametrize("fails", [False, True])
    @pytest.mark.parametrize("overridden", [False, True])
    @pytest.mark.parametrize("discussion", [False, True])
    @pytest.mark.parametrize(
        ("reset_context", "fresh_session"), [(False, False), (False, True), (True, False)]
    )
    async def test_result(
        self,
        *,
        generation_check: GenerationCheck,
        prompt: str,
        slack_direct: bool,
        fails: bool,
        overridden: bool,
        discussion: bool,
        reset_context: bool,
        fresh_session: bool,
    ) -> None:
        await generation_check(
            prompt=prompt,
            slack_direct=slack_direct,
            fails=fails,
            overridden=overridden,
            discussion=discussion,
            reset_context=reset_context,
            fresh_session=fresh_session,
        )

    @pytest.mark.parametrize("account_error", ["authentication_failed", "rate_limit"])
    @pytest.mark.parametrize("discussion", [False, True])
    async def test_account_failover(
        self,
        generation_check: GenerationCheck,
        account_error: str,
        discussion: bool,
    ) -> None:
        await generation_check(
            prompt="Ответь",
            fails=False,
            overridden=False,
            discussion=discussion,
            reset_context=False,
            fresh_session=False,
            account_error=account_error,
        )

    @pytest.mark.parametrize("failover_outcome", ["wait", "unavailable", "same"])
    async def test_no_backup(
        self,
        generation_check: GenerationCheck,
        failover_outcome: str,
    ) -> None:
        await generation_check(
            prompt="Ответь",
            fails=False,
            overridden=False,
            discussion=True,
            reset_context=False,
            fresh_session=False,
            account_error="authentication_failed",
            failover_outcome=failover_outcome,
        )


class TestExcludedChats:
    async def test_queued_request(
        self,
        db_session: AsyncSession,
        current_user: User,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        generation_id = uuid.uuid4()
        chat = Chat(
            user_id=current_user.id,
            title="Исключённый",
            slack_team_id="T1",
            slack_channel_id="C1",
            slack_thread_ts="1.000001",
            generation_id=generation_id,
            generation_status="queued",
        )
        db_session.add_all(
            [
                chat,
                SlackConnection(
                    user_id=current_user.id,
                    team_id="T1",
                    slack_user_id="U1",
                    excluded_channel_ids=["C1"],
                ),
            ]
        )
        await db_session.commit()
        monkeypatch.setattr(
            chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
        )

        @asynccontextmanager
        async def connection() -> AsyncIterator[Redis]:
            yield redis_client

        async def heartbeat(*args: Any) -> None:
            await asyncio.Event().wait()

        def unexpected(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Excluded chat must not prepare a workspace or call the model")

        monkeypatch.setattr(chat_generation, "redis_connection", connection)
        monkeypatch.setattr(chat_generation, "_heartbeat", heartbeat)
        monkeypatch.setattr(chat_generation, "prepare_chat_workspace", unexpected)
        monkeypatch.setattr(chat_generation, "choose_chat_route", unexpected)
        await chat_generation.execute_generation(chat.id, generation_id)
        await db_session.refresh(chat)
        assert chat.generation_status == "failed"
        assert chat.generation_error == "Чат исключён из подключения Slack"


class TestChatSession:
    @pytest.mark.parametrize("fresh_session", [False, True])
    async def test_template_mcp(
        self, generation_check: GenerationCheck, fresh_session: bool
    ) -> None:
        await generation_check(
            prompt="Ответь",
            fails=False,
            overridden=False,
            discussion=False,
            reset_context=False,
            fresh_session=fresh_session,
            with_mcp=True,
        )

    async def test_completion_boundary(self, generation_check: GenerationCheck) -> None:
        await generation_check(
            prompt="Ответь",
            fails=False,
            overridden=False,
            discussion=False,
            reset_context=False,
            fresh_session=True,
            newer_unread=True,
        )


class TestChatGenerationContext:
    def test_discussion_format_is_local(self) -> None:
        result = chat_generation._prompt("Объясни **Markdown**", [], [], discussion=True)
        assert "Объясни **Markdown**" in result
        assert "Slack mrkdwn" not in result
        assert "Не используй Markdown" not in result

    @pytest.mark.parametrize("discussion", [False, True])
    async def test_write_without_task(
        self, generation_check: GenerationCheck, discussion: bool
    ) -> None:
        await generation_check(
            prompt="Сохрани правило в базу знаний",
            fails=False,
            overridden=False,
            discussion=discussion,
            reset_context=False,
            fresh_session=False,
            with_knowledge=True,
        )


class TestChatGenerationUpdates:
    @pytest.mark.parametrize("discussion", [False, True])
    @pytest.mark.parametrize(
        "provider_error,error_turns",
        [
            ("server_overloaded", 1),
            ("server_overloaded", 3),
            ("server_error", 2),
            ("invalid_request", 1),
            ("billing_error", 1),
        ],
    )
    async def test_provider_failure_retries(
        self,
        *,
        provider_error: str,
        error_turns: int,
        discussion: bool,
        tmp_path: Path,
        db_session: AsyncSession,
        current_user: User,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _check_generation(
            prompt="Проверь код",
            fails=False,
            overridden=False,
            discussion=discussion,
            reset_context=False,
            fresh_session=False,
            tmp_path=tmp_path,
            db_session=db_session,
            current_user=current_user,
            redis_client=redis_client,
            monkeypatch=monkeypatch,
            provider_error=provider_error,
            error_turns=error_turns,
        )

    @pytest.mark.parametrize("discussion", [False, True])
    @pytest.mark.parametrize("stage", ["prepare", "turn", "retry"])
    async def test_stop_generation_lifecycle(
        self,
        *,
        stage: str,
        discussion: bool,
        tmp_path: Path,
        db_session: AsyncSession,
        current_user: User,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _check_generation(
            prompt="Проверь код",
            fails=False,
            overridden=False,
            discussion=discussion,
            reset_context=False,
            fresh_session=False,
            tmp_path=tmp_path,
            db_session=db_session,
            current_user=current_user,
            redis_client=redis_client,
            monkeypatch=monkeypatch,
            provider_error="server_overloaded" if stage == "retry" else None,
            error_turns=3 if stage == "retry" else 0,
            stop_stage=stage,
        )

    @pytest.mark.parametrize(
        "followup_case",
        ["queued", "injected", "returned", "unknown", "edited", "cleared", "whitespace"],
    )
    @pytest.mark.parametrize("discussion", [False, True])
    async def test_followup_in_generation(
        self, generation_check: GenerationCheck, followup_case: str, discussion: bool
    ) -> None:
        await generation_check(
            prompt="Ответь",
            fails=False,
            overridden=False,
            discussion=discussion,
            reset_context=False,
            fresh_session=False,
            followup_case=followup_case,
        )
