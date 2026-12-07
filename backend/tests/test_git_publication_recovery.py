"""Регрессии ревью: изоляция transport, lease, SDK и поздний clone."""

import asyncio
import json
import os
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
)
from claude_agent_sdk.types import McpSdkServerConfig

from clients.agent_session import AgentSession as ClaudeCodeSession
from db.models.enums import MergeStatus
from services import git_agent, git_ops, task_workspace
from services.errors import ConflictError
from services.git_snapshot import GitSnapshot
from services.nodes.dispatch import execute_llm_node
from tests.fakes import FakeClaudeAgentClient, make_result_message
from tests.git_support import GIT_AUTHOR_ARGS, init_bare_origin, run
from tests.test_git_agent import WorkspaceValues, operation
from tests.test_git_agent import git_workspace as git_workspace


def commit(path: Path, name: str) -> str:
    (path / name).write_text(name)
    run("git", "add", name, cwd=path)
    run("git", *GIT_AUTHOR_ARGS, "commit", "-m", name, cwd=path)
    return run("git", "rev-parse", "HEAD", cwd=path).strip()


def sdk_call(call_id: str, repository_id: str) -> AssistantMessage:
    return AssistantMessage(
        model="test",
        content=[
            ToolUseBlock(
                id=call_id,
                name="mcp__tracker-git__push",
                input={"repository_id": repository_id, "expected_sha": "a" * 40},
            )
        ],
    )


def sdk_result(call_id: str, *, error: bool, payload: str) -> UserMessage:
    return UserMessage(
        content=[
            ToolResultBlock(
                tool_use_id=call_id,
                is_error=error,
                content=payload,
            )
        ]
    )


class TestGitIsolation:
    @pytest.mark.parametrize("metadata_swap", [False, True])
    async def test_origin_rewrite(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        metadata_swap: bool,
    ) -> None:
        values = git_workspace
        origin, _, binding, path, _ = values
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        victim = init_bare_origin(elsewhere)
        victim_config = (victim / "config").read_bytes()
        sha = commit(path, "feature.txt")
        real = git_ops._run_git

        async def mutate(*args: str, **kwargs: Any) -> tuple[int, str, str]:
            if args[0] == "push":
                if metadata_swap:
                    (path / ".git").rename(path / ".git-original")
                    (path / ".git").symlink_to(victim, target_is_directory=True)
                else:
                    run("git", "config", "remote.origin.url", str(victim), cwd=path)
                    run("git", "config", f"url.{victim}.insteadOf", str(origin), cwd=path)
            return await real(*args, **kwargs)

        monkeypatch.setattr(git_agent, "_run_git", mutate)
        if metadata_swap:
            with pytest.raises(OSError):
                await operation("push", values, expected_sha=sha)
        else:
            result = await operation("push", values, expected_sha=sha)
            assert result["remote_sha"] == sha
        assert (
            run("git", "rev-parse", f"refs/heads/{binding.branch_name}", cwd=origin).strip() == sha
        )
        assert not run("git", "branch", "--list", binding.branch_name, cwd=victim).strip()
        assert (victim / "config").read_bytes() == victim_config

    async def test_changed_symlink(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        values = git_workspace
        path = values[3]
        snapshot = GitSnapshot(path)
        private = tmp_path / "private"
        private.write_text("private-must-not-be-read")
        real_stat = os.stat

        def swap(name: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            result = real_stat(name, *args, **kwargs)
            if name == "HEAD" and kwargs.get("dir_fd") == snapshot.fd:
                (path / ".git" / "HEAD").unlink()
                (path / ".git" / "HEAD").symlink_to(private)
            return result

        monkeypatch.setattr(os, "stat", swap)
        try:
            with pytest.raises(OSError):
                snapshot.capture()
            assert not (snapshot.directory / "HEAD").exists()
        finally:
            snapshot.close()


class TestLease:
    async def test_rebased_push(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        origin, _, binding, path, _ = values
        old = commit(path, "feature.txt")
        await operation("push", values, expected_sha=old)
        other = tmp_path / "other"
        run("git", "clone", str(origin), str(other), cwd=tmp_path)
        commit(other, "base.txt")
        run("git", "push", "origin", "main", cwd=other)
        fetched = await operation("fetch", values)
        assert fetched["remote_sha"] == old
        run("git", *GIT_AUTHOR_ARGS, "rebase", "origin/main", cwd=path)
        rewritten = run("git", "rev-parse", "HEAD", cwd=path).strip()
        assert rewritten != old
        with pytest.raises(git_ops.GitOperationError):
            await operation("push", values, expected_sha=rewritten)
        result = await operation("push", values, expected_sha=rewritten, expected_remote_sha=old)
        assert result["remote_sha"] == rewritten
        repeated = await operation("push", values, expected_sha=rewritten, expected_remote_sha=old)
        assert repeated["remote_sha"] == rewritten
        # Серверная ветка меняется после получения lease: чужие изменения сохраняются.
        run("git", "fetch", "origin", cwd=other)
        run(
            "git", "checkout", "-b", binding.branch_name, f"origin/{binding.branch_name}", cwd=other
        )
        advanced = commit(other, "concurrent.txt")
        run("git", "push", "origin", binding.branch_name, cwd=other)
        with pytest.raises(git_ops.GitOperationError):
            await operation("push", values, expected_sha=rewritten, expected_remote_sha=old)
        assert (
            run("git", "rev-parse", f"refs/heads/{binding.branch_name}", cwd=origin).strip()
            == advanced
        )

    async def test_fetched_revision(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        origin, _, binding, path, _ = values
        old = commit(path, "feature.txt")
        await operation("push", values, expected_sha=old)
        other = tmp_path / "other"
        run("git", "clone", str(origin), str(other), cwd=tmp_path)
        run(
            "git", "checkout", "-b", binding.branch_name, f"origin/{binding.branch_name}", cwd=other
        )
        newer = commit(other, "after-fetch.txt")
        real = git_ops._run_git

        async def advance(*args: str, **kwargs: Any) -> tuple[int, str, str]:
            result = await real(*args, **kwargs)
            if args[0] == "fetch" and args[-1].endswith(f"origin/{binding.branch_name}"):
                run("git", "push", "origin", binding.branch_name, cwd=other)
            return result

        monkeypatch.setattr(git_agent, "_run_git", advance)
        result = await operation("fetch", values)
        assert result["remote_sha"] == old
        assert run("git", "rev-parse", f"origin/{binding.branch_name}", cwd=path).strip() == old
        assert (
            run("git", "rev-parse", f"refs/heads/{binding.branch_name}", cwd=origin).strip()
            == newer
        )


class TestPublicationEvents:
    @pytest.mark.parametrize(
        "raw_error",
        [
            "database unavailable",
            "Input validation error",
            '{"status":"error"}',
        ],
    )
    async def test_sdk_error(self, raw_error: str) -> None:
        guard = git_agent.GitPublicationGuard()
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    sdk_call("failed", str(uuid.uuid4())),
                    sdk_result("failed", error=True, payload=raw_error),
                    make_result_message(),
                ]
            ]
        )
        outcome = await execute_llm_node(
            ClaudeCodeSession(client=fake, publication_guard=guard), "publish"
        )
        assert not outcome.success
        assert outcome.operation_failed
        assert raw_error not in (outcome.error_message or "")

    @pytest.mark.parametrize("wrong_id", ["shop-service", str(uuid.uuid4())])
    @pytest.mark.parametrize("schema_error", [False, True])
    async def test_corrected_arguments(
        self,
        wrong_id: str,
        schema_error: bool,
    ) -> None:
        guard = git_agent.GitPublicationGuard()
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    sdk_call("bad-id", wrong_id),
                    sdk_result(
                        "bad-id",
                        error=True,
                        payload="Input validation error: expected_sha is required"
                        if schema_error
                        else json.dumps(
                            {
                                "status": "error",
                                "code": "not_found",
                                "error": "Репозиторий не принадлежит задаче",
                            }
                        ),
                    ),
                    sdk_call("corrected", str(uuid.uuid4())),
                    sdk_result(
                        "corrected",
                        error=False,
                        payload=json.dumps(
                            {
                                "status": "passed",
                                "sha": "a" * 40,
                                "remote_sha": "a" * 40,
                            }
                        ),
                    ),
                    make_result_message(),
                ]
            ]
        )
        outcome = await execute_llm_node(
            ClaudeCodeSession(client=fake, publication_guard=guard), "publish"
        )
        assert outcome.success

    @pytest.mark.parametrize("error", [False, True])
    async def test_followup_publication(self, error: bool) -> None:
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    AssistantMessage(
                        model="test", content=[ToolUseBlock(id="read", name="Read", input={})]
                    ),
                    sdk_result("read", error=False, payload="ok"),
                    make_result_message(),
                ]
            ]
        )
        fake.message_delay_seconds = 0.03
        fake.hold_injections = True
        fake.refuse_cancel = True
        fake.followup_turn = [
            sdk_call("push", str(uuid.uuid4())),
            sdk_result(
                "push",
                error=error,
                payload=json.dumps(
                    {
                        "status": "error",
                        "code": "git_authentication",
                        "error": "Git отклонил учётные данные",
                    }
                    if error
                    else {"status": "passed", "sha": "a" * 40, "remote_sha": "a" * 40}
                ),
            ),
            make_result_message(),
        ]
        session = ClaudeCodeSession(client=fake, publication_guard=git_agent.GitPublicationGuard())
        turn = asyncio.create_task(execute_llm_node(session, "work"))
        async with asyncio.timeout(5):
            while session.injection_refusal() == "no_turn":
                await asyncio.sleep(0.001)
            await session.inject_prompt("Опубликуй изменения", str(uuid.uuid4()))
            outcome = await turn
        assert outcome.success is not error
        assert outcome.operation_failed is error

    async def test_missing_result(self) -> None:
        guard = git_agent.GitPublicationGuard()
        fake = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    sdk_call("unfinished", str(uuid.uuid4())),
                    make_result_message(),
                ]
            ]
        )
        assert not (
            await execute_llm_node(
                ClaudeCodeSession(client=fake, publication_guard=guard), "publish"
            )
        ).success


class TestGitRecovery:
    async def test_late_clone_timeout(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        _, repository, binding, _, task = values
        (tmp_path / "late").mkdir()
        monkeypatch.setattr(
            task_workspace,
            "load_task_repositories",
            AsyncMock(return_value=[(binding, repository)]),
        )
        monkeypatch.setattr(task_workspace, "_write_templates", AsyncMock())
        monkeypatch.setattr(
            task_workspace,
            "clone_task_repository",
            AsyncMock(
                side_effect=git_ops.GitOperationError(
                    "git_timeout",
                    "Превышено время Git-операции",
                    is_transient=True,
                )
            ),
        )
        logged = AsyncMock()
        monkeypatch.setattr(task_workspace, "_log_clone_failure", logged)
        assert (
            await task_workspace.clone_missing_repositories(
                AsyncMock(),
                task=task,
                repos_root=tmp_path / "late",
                tolerate_errors=True,
            )
            == []
        )
        logged.assert_awaited_once()

    @pytest.mark.parametrize("unexpected", [False, True])
    async def test_journal_errors(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        unexpected: bool,
    ) -> None:

        values = git_workspace
        _, repository, binding, _, task = values
        binding.merge_status = MergeStatus.NOT_PUSHED
        tools: dict[str, Any] = {}

        def capture(**kwargs: Any) -> McpSdkServerConfig:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        db = AsyncMock()
        db.get.return_value = task

        @asynccontextmanager
        async def context(*args: Any, **kwargs: Any) -> AsyncIterator[AsyncMock]:
            yield db

        monkeypatch.setattr(git_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(git_agent, "async_session_factory", context)
        monkeypatch.setattr(git_agent, "redis_connection", context)
        monkeypatch.setattr(git_agent, "acquire_task_operation_lock", context)
        monkeypatch.setattr(
            git_agent, "load_task_repositories", AsyncMock(return_value=[(binding, repository)])
        )
        error = (
            RuntimeError("secret-must-not-leak")
            if unexpected
            else git_ops.GitOperationError(
                "git_authentication",
                "Git отклонил учётные данные",
            )
        )
        monkeypatch.setattr(git_agent, "repository_operation", AsyncMock(side_effect=error))
        journal = AsyncMock()
        monkeypatch.setattr(git_agent, "write_app_log", journal)
        await git_agent.build_git_tools(task)
        result = await tools["push"].handler(
            {"repository_id": str(repository.id), "expected_sha": "a" * 40}
        )
        assert result["is_error"]
        assert "secret-must-not-leak" not in str(result)
        journal.assert_awaited_once()
        saved = journal.call_args.kwargs
        assert saved["task_id"] == task.id
        assert saved["context"]["repository_id"] == str(repository.id)
        assert saved["context"]["operation"] == "push"
        assert "secret-must-not-leak" not in str(saved)


class TestGitSnapshot:
    async def test_cancellation(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        values = git_workspace
        snapshot = GitSnapshot(values[3])
        started = threading.Event()
        stopped = threading.Event()

        def capture() -> None:
            started.set()
            snapshot.cancelled.wait(5)
            stopped.set()

        monkeypatch.setattr(snapshot, "capture", capture)
        copying = asyncio.create_task(snapshot.copy())
        try:
            assert await asyncio.to_thread(started.wait, 1)
            copying.cancel()
            with pytest.raises(asyncio.CancelledError):
                await copying
            assert stopped.is_set()
        finally:
            snapshot.close()

    @pytest.mark.parametrize("export", [False, True])
    async def test_repeated_cancellation(
        self,
        git_workspace: WorkspaceValues,
        monkeypatch: pytest.MonkeyPatch,
        export: bool,
    ) -> None:
        snapshot = GitSnapshot(git_workspace[3])
        started, release = threading.Event(), threading.Event()
        events: list[str] = []

        def capture() -> None:
            started.set()
            release.wait(5)
            os.fstat(snapshot.fd)
            events.append("stopped")

        def publish(branches: tuple[str, ...]) -> None:
            capture()

        monkeypatch.setattr(snapshot, "capture", capture)
        monkeypatch.setattr(snapshot, "publish_fetch", publish)

        async def copy() -> None:
            try:
                await snapshot.copy(("main",) if export else None)
            finally:
                events.append("closed")
                snapshot.close()

        copying = asyncio.create_task(copy())
        try:
            assert await asyncio.to_thread(started.wait, 1)
            for _ in range(3):
                copying.cancel()
                await asyncio.sleep(0.01)
                assert not copying.done()
                assert snapshot.fd >= 0
                assert snapshot.directory.exists()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await copying
        assert events == ["stopped", "closed"]

    @pytest.mark.parametrize("state", ["clean", "staged", "unstaged", "staged_reverted"])
    async def test_split_index(self, git_workspace: WorkspaceValues, state: str) -> None:
        path = git_workspace[3]
        run("git", "update-index", "--split-index", cwd=path)
        tracked = path / run("git", "ls-files", cwd=path).splitlines()[0]
        original = tracked.read_bytes()
        if state != "clean":
            tracked.write_bytes(original + b"changed\n")
            if state != "unstaged":
                run("git", "add", str(tracked), cwd=path)
            if state == "staged_reverted":
                tracked.write_bytes(original)
        index = (path / ".git" / "index").read_bytes()
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        if state == "clean":
            result = await operation("push", git_workspace, expected_sha=sha)
            assert result["remote_sha"] == sha
        else:
            with pytest.raises(ConflictError):
                await operation("push", git_workspace, expected_sha=sha)
        assert (path / ".git" / "index").read_bytes() == index

    async def test_shared_index_symlink(
        self, git_workspace: WorkspaceValues, tmp_path: Path
    ) -> None:
        path = git_workspace[3]
        run("git", "update-index", "--split-index", cwd=path)
        snapshot = GitSnapshot(path)
        private = tmp_path / "private"
        private.write_text("private-must-not-be-read")
        shared = next((path / ".git").glob("sharedindex.*"))
        shared.unlink()
        shared.symlink_to(private)
        try:
            with pytest.raises(OSError):
                snapshot.capture()
            assert not (snapshot.directory / shared.name).exists()
        finally:
            snapshot.close()
