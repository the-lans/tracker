"""
Два слоя текстов, права администратора и снимок на время сессии.
"""

import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from clients.claude_agent import TrackerSdkClient, build_claude_agent_options
from db.models.enums import NodeType, TaskStatus
from db.models.pipelines import Node
from prompts.catalog import definitions, prompt_text
from services.agent_prompts import load_prompt_texts, recovery_notice
from services.nodes.dispatch import execute_node
from services.plan_execution import implementation_prompt
from tests.fakes import FakeClaudeAgentClient, make_result_message
from tests.test_session_worker import _add_node, _make_task, _run_worker
from tests.worker_support import WorkerEnv


class TestPromptCatalog:
    def test_templates_render(self) -> None:
        for entry in definitions().values():
            rendered = entry.text.format(**dict.fromkeys(entry.variables, "sample"))
            assert rendered.strip()
        assert {entry.kind for entry in definitions().values()} == {"system", "message"}

    def test_chat_system_prompt_language_and_credentials(self) -> None:
        text = prompt_text("system.chat")
        assert text.startswith("You are")
        assert "./access_task.txt" in text
        assert "Respond in Russian" in text
        assert "Never reveal secrets" in text
        translation = Path(__file__).parents[1] / "prompts" / "README.md"
        assert "./access_task.txt" in translation.read_text()
        assert "prompts/README.md" in definitions()["system.chat"].description

    def test_slack_draft_formatting_is_scoped_in_system_prompt(self) -> None:
        text = prompt_text("system.chat")
        assert "Slack mrkdwn" in text
        assert "*bold*, _italic_, ~strikethrough~" in text
        assert "Do not use Markdown **bold**" in text
        assert "Preserve Slack mentions" in text
        assert "not to local discussions" in text

    async def test_defaults(self, admin_client: AsyncClient, db_session: AsyncSession) -> None:
        response = await admin_client.get("/agent-prompts")
        assert response.status_code == 200
        entries = response.json()
        assert len(entries) == len(definitions()) == 16
        assert all(not entry["overridden"] and entry["revision"] == 0 for entry in entries)
        assert await load_prompt_texts(db_session) == {
            key: entry.text for key, entry in definitions().items()
        }

    async def test_override_reset(
        self, admin_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        key = "system.git"
        saved = await admin_client.put(
            f"/agent-prompts/{key}", json={"text": "Custom Git rules", "revision": 0}
        )
        assert saved.status_code == 200
        current = saved.json()
        assert current["overridden"]
        assert current["text"] == "Custom Git rules"
        assert current["default_text"] == prompt_text(key)
        assert (await load_prompt_texts(db_session))[key] == "Custom Git rules"
        reset = await admin_client.delete(f"/agent-prompts/{key}?revision={current['revision']}")
        assert reset.status_code == 200
        assert not reset.json()["overridden"]
        assert (await load_prompt_texts(db_session))[key] == prompt_text(key)
        # Сохранённая ранее карточка не может перезаписать сброс или новое переопределение.
        stale = await admin_client.put(
            f"/agent-prompts/{key}", json={"text": "stale", "revision": current["revision"]}
        )
        assert stale.status_code == 409
        fresh = await admin_client.put(
            f"/agent-prompts/{key}", json={"text": "fresh", "revision": reset.json()["revision"]}
        )
        assert fresh.status_code == 200

    @pytest.mark.parametrize(
        "text", [" ", "{other}", "{plan.__class__}", "{plan!r}", "{", "no variables"]
    )
    async def test_invalid_template(self, admin_client: AsyncClient, text: str) -> None:
        response = await admin_client.put(
            "/agent-prompts/message.plan_implementation", json={"text": text, "revision": 0}
        )
        assert response.status_code == 422

    async def test_fixed_catalog(self, admin_client: AsyncClient) -> None:
        unknown = await admin_client.put(
            "/agent-prompts/missing", json={"text": "text", "revision": 0}
        )
        assert unknown.status_code == 404
        kind_change = await admin_client.put(
            "/agent-prompts/system.git", json={"text": "text", "revision": 0, "kind": "message"}
        )
        assert kind_change.status_code == 422

    @pytest.mark.parametrize("method", ["get", "put", "delete"])
    async def test_admin_only(self, authed_client: AsyncClient, method: str) -> None:
        if method == "get":
            response = await authed_client.get("/agent-prompts")
        elif method == "put":
            response = await authed_client.put(
                "/agent-prompts/system.git", json={"text": "text", "revision": 0}
            )
        else:
            response = await authed_client.delete("/agent-prompts/system.git?revision=0")
        assert response.status_code == 403


class TestPromptSnapshot:
    async def test_session_snapshot(
        self, admin_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        first = await load_prompt_texts(db_session)
        options = build_claude_agent_options(
            resume_session_id=None,
            cwd="/tmp",
            permission_mode=None,
            mcp_servers={"tracker-git": {"command": "unused"}},
            claude_config_dir="/tmp",
            enable_remote_control=False,
            prompt_texts=first,
        )
        session = ClaudeCodeSession(client=TrackerSdkClient(options=options, prompt_texts=first))
        response = await admin_client.put(
            "/agent-prompts/system.git", json={"text": "new session rules", "revision": 0}
        )
        assert response.status_code == 200
        latest = await load_prompt_texts(db_session)
        assert session.prompt_text("system.git") == first["system.git"]
        restored_options = build_claude_agent_options(
            resume_session_id="existing",
            cwd="/tmp",
            permission_mode=None,
            mcp_servers={"tracker-git": {"command": "unused"}},
            claude_config_dir="/tmp",
            enable_remote_control=False,
            prompt_texts=latest,
        )
        assert isinstance(restored_options.system_prompt, dict)
        assert restored_options.system_prompt.get("append") == "new session rules"
        restored = ClaudeCodeSession(
            client=TrackerSdkClient(options=restored_options, prompt_texts=latest)
        )
        assert restored.prompt_text("system.git") == "new session rules"

    def test_implementation_template(self) -> None:
        text = implementation_prompt(
            "approved plan",
            template="{protocol}/{completed_status}: {plan}",
            recovery_notice="recovery",
        )
        assert text == "tracker-plan-result-v1/completed: approved plan\n\nrecovery"


class TestRuntimePrompts:
    async def test_node_override(self, admin_client: AsyncClient, db_session: AsyncSession) -> None:
        saved = await admin_client.put(
            "/agent-prompts/message.test_environment",
            json={
                "text": "\nCustom environment {repository_id}",
                "revision": 0,
            },
        )
        assert saved.status_code == 200
        client = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        client.prompt_texts = await load_prompt_texts(db_session)
        session = ClaudeCodeSession(client=client)
        repository_id = uuid.uuid4()
        outcome = await execute_node(
            Node(node_type=NodeType.PLAIN_PROMPT, test_repository_id=repository_id),
            prompt="user request",
            claude_session=session,
            repos_path=Path("/tmp"),
            timeout_seconds=5,
        )
        assert outcome.success
        assert client.queries == [f"user request\nCustom environment {repository_id}"]

    async def test_worker_override(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
    ) -> None:
        saved = await admin_client.put(
            "/agent-prompts/system.git",
            json={
                "text": "Instance Git instructions",
                "revision": 0,
            },
        )
        assert saved.status_code == 200
        task = await _make_task(db_session, status=TaskStatus.QUEUED)
        await _add_node(db_session, task, order_index=0)
        worker_env.client = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]])
        await _run_worker(task)
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert worker_env.client.prompt_texts["system.git"] == "Instance Git instructions"
        assert "Instance Git instructions" in str(worker_env.options[0].system_prompt)

    async def test_replace_snapshot(self) -> None:
        old = FakeClaudeAgentClient(messages_per_query=[])
        old.prompt_texts = {"message.ci_agent": "old instruction"}
        replacement = FakeClaudeAgentClient(messages_per_query=[])
        replacement.prompt_texts = {"message.ci_agent": "new instruction"}
        session = ClaudeCodeSession(client=old)
        await session.connect()
        assert session.prompt_text("message.ci_agent") == "old instruction"
        await session.replace_client(replacement)
        assert session.prompt_text("message.ci_agent") == "new instruction"
        assert old.disconnected
        await session.disconnect()

    def test_recovery_template(self) -> None:
        checkpoint = {
            "recovery_notice": "old instruction with saved answer",
            "recovery_prompt": {
                "key": "message.recovered_answers",
                "values": {"answers": "saved answer"},
            },
        }
        current = {"message.recovered_answers": "new instruction: {answers}"}
        assert (
            recovery_notice(checkpoint, resolve=current.__getitem__)
            == "new instruction: saved answer"
        )
        assert (
            recovery_notice({"recovery_notice": "legacy"}, resolve=current.__getitem__) == "legacy"
        )


async def test_chat_reply_override_and_reset(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    from services.chat_generation import _prompt

    key = "message.chat_reply"
    text = "Новые правила. {repository_versions} {message_history}{user_instructions}"
    saved = await admin_client.put(f"/agent-prompts/{key}", json={"text": text, "revision": 0})
    assert saved.status_code == 200
    assert _prompt("Кратко", [], [], await load_prompt_texts(db_session)).startswith(
        "Новые правила."
    )
    invalid = await admin_client.put(
        f"/agent-prompts/{key}", json={"text": "Нет контекста", "revision": 1}
    )
    assert invalid.status_code == 422
    reset = await admin_client.delete(f"/agent-prompts/{key}?revision=1")
    assert reset.status_code == 200
    assert _prompt("", [], [], await load_prompt_texts(db_session)).startswith(
        "Подготовь один точный ответ"
    )


class TestChatSystemPrompt:
    @pytest.mark.parametrize("git", [False, True])
    def test_chat_instructions_are_system_instructions(self, *, git: bool) -> None:
        options = build_claude_agent_options(
            resume_session_id=None,
            cwd="/tmp",
            permission_mode="default",
            mcp_servers={"tracker-git": {"command": "unused"}} if git else {},
            claude_config_dir="/tmp",
            enable_remote_control=False,
            additional_system_prompt="Стартовые инструкции чата",
            prompt_texts={"system.git": "Правила Git"},
        )
        assert isinstance(options.system_prompt, dict)
        assert options.system_prompt.get("preset") == "claude_code"
        assert options.system_prompt.get("append") == (
            "Правила Git\nСтартовые инструкции чата" if git else "Стартовые инструкции чата"
        )
