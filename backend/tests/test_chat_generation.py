"""Генерация: сохранность черновика, фиксация версии и продолжение сессии."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.enums import ReasoningEffort
from db.models.users import User
from services import chat_generation
from services.chat_workspace import RepositorySnapshot
from services.ci_turn_gate import reservation_key
from services.llm_account_choice import LlmLimitWaitError
from services.llm_routing import TurnRoute
from tests.factories import make_llm_account
from tests.test_plan_mode import _non_closing_session_factory


async def test_worker_leaves_queued_generation_during_deployment(
    redis_client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.maintenance import MAINTENANCE_KEY
    from tasks import chat_generation as task

    @asynccontextmanager
    async def connection():  # type: ignore[no-untyped-def]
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
    from services.errors import ServiceUnavailableError
    from services.maintenance import MAINTENANCE_KEY
    from tasks import chat_generation as task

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


async def test_deployment_counts_running_chat_generations(
    db_session: AsyncSession, current_user: User
) -> None:
    from tests.test_deploy_sessions import _deploy

    before = (await _deploy.deployment_state(db_session)).blockers
    chat = Chat(id=uuid.uuid4(), user_id=current_user.id, title="Тест", generation_status="running")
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
        await callback("Write", {"file_path": str(output / "answer.txt")}, None),
        PermissionResultAllow,
    )
    assert isinstance(
        await callback("Write", {"file_path": str(tmp_path / "repo.py")}, None),
        PermissionResultDeny,
    )
    assert isinstance(await callback("Bash", {"command": "echo x"}, None), PermissionResultDeny)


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
    async def connection():  # type: ignore[no-untyped-def]
        yield redis_client

    async def heartbeat(*args: Any) -> None:
        await asyncio.Event().wait()

    async def snapshot(*args: Any, **kwargs: Any) -> list[RepositorySnapshot]:
        return []

    async def route(*args: Any, **kwargs: Any) -> None:
        raise LlmLimitWaitError(datetime.now(UTC) + timedelta(minutes=5))

    monkeypatch.setattr(chat_generation, "redis_connection", connection)
    monkeypatch.setattr(chat_generation, "_heartbeat", heartbeat)
    monkeypatch.setattr(chat_generation, "prepare_snapshot", snapshot)
    monkeypatch.setattr(chat_generation, "choose_chat_route", route)
    monkeypatch.setattr(chat_generation, "remove_snapshot", lambda *args: None)
    retry = await chat_generation.execute_generation(chat.id, generation_id)
    await db_session.refresh(chat)
    assert retry is not None and retry == chat.generation_next_attempt_at
    assert chat.generation_status == "awaiting_limit" and chat.draft == "Старый ответ"


@pytest.mark.parametrize("prompt", ["", "Ответь"])
@pytest.mark.parametrize("fails", [False, True])
async def test_generation_result_and_previous_draft(
    prompt: str,
    fails: bool,
    tmp_path: Path,
    db_session: AsyncSession,
    current_user: User,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = await make_llm_account(db_session, owner_id=current_user.id)
    chat = Chat(
        id=uuid.uuid4(),
        user_id=current_user.id,
        title="Тред",
        draft="Старый ответ",
        session_id="old-session",
    )
    db_session.add(chat)
    await db_session.commit()
    generation_id = uuid.uuid4()
    newer_generation_id = uuid.uuid4()
    newer_reservation = reservation_key(current_user.id, newer_generation_id)
    await redis_client.set(newer_reservation, str(account.id))
    chat.generation_id = generation_id
    chat.generation_status = "queued"
    chat.generation_prompt = prompt
    db_session.add(ChatMessage(id=uuid.uuid4(), chat_id=chat.id, author="U2", content="Где код?"))
    await db_session.commit()
    observed: dict[str, Any] = {}
    monkeypatch.setattr(
        chat_generation, "async_session_factory", _non_closing_session_factory(db_session)
    )

    @asynccontextmanager
    async def redis_connection():  # type: ignore[no-untyped-def]
        yield redis_client

    @asynccontextmanager
    async def token(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        observed["token_id"] = args[1]
        yield "session-token"

    async def heartbeat(*args: Any) -> None:
        await asyncio.Event().wait()

    async def snapshot(*args: Any, **kwargs: Any) -> list[RepositorySnapshot]:
        return [RepositorySnapshot(uuid.uuid4(), "service", "abc123")]

    async def route(*args: Any, **kwargs: Any) -> TurnRoute:
        return TurnRoute(account.id, "prefix", "model", ReasoningEffort.LOW, ReasoningEffort.LOW)

    async def cli_env(**kwargs: Any) -> tuple[dict[str, str], Path, Path, Path]:
        return {}, tmp_path, tmp_path, tmp_path

    async def publish(*args: Any) -> None:
        observed["route_id"] = args[1]
        return None

    class FakeSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def connect(self) -> None:
            pass

        async def send_and_collect_text(self, prompt: str) -> Any:
            observed["prompt"] = prompt
            if fails:
                raise RuntimeError("failure")
            return SimpleNamespace(is_error=False, text="Новый ответ", session_id="new-session")

        async def disconnect(self) -> None:
            pass

    def options(**kwargs: Any) -> Any:
        observed["resume"] = kwargs["resume_session_id"]
        return SimpleNamespace(tools=None, max_turns=None)

    monkeypatch.setattr(chat_generation, "redis_connection", redis_connection)
    monkeypatch.setattr(chat_generation, "llm_session_token", token)
    monkeypatch.setattr(chat_generation, "_heartbeat", heartbeat)
    monkeypatch.setattr(chat_generation, "prepare_snapshot", snapshot)
    monkeypatch.setattr(chat_generation, "choose_chat_route", route)
    monkeypatch.setattr(chat_generation, "build_chat_cli_env", cli_env)
    monkeypatch.setattr(chat_generation, "publish_route", publish)
    monkeypatch.setattr(chat_generation, "ClaudeCodeSession", FakeSession)
    monkeypatch.setattr(chat_generation, "TrackerSdkClient", lambda **kwargs: None)
    monkeypatch.setattr(chat_generation, "build_claude_agent_options", options)
    monkeypatch.setattr(chat_generation, "chat_config_dir", lambda _: tmp_path)
    monkeypatch.setattr(chat_generation, "ensure_history_retention", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_generation, "remove_snapshot", lambda *args: None)
    assert await chat_generation.execute_generation(chat.id, generation_id) is None
    await db_session.refresh(chat)
    assert observed["resume"] == "old-session"
    assert observed["token_id"] == generation_id and observed["route_id"] == generation_id
    assert await redis_client.get(newer_reservation) is not None
    await redis_client.delete(newer_reservation)
    assert "Где код?" in observed["prompt"] and "abc123" in observed["prompt"]
    if fails:
        assert chat.generation_status == "failed" and chat.draft == "Старый ответ"
    else:
        assert chat.generation_status == "idle" and chat.draft == "Новый ответ"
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
