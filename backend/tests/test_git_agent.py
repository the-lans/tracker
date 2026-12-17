"""
Сетевые операции агента проверяются реальным Git на локальном bare-origin.
"""

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from claude_agent_sdk import create_sdk_mcp_server
from claude_agent_sdk.types import McpSdkServerConfig
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from clients.agent_session import AgentSession as ClaudeCodeSession
from clients.gitlab import GitlabClient
from db.models.enums import MergeStatus, PermissionMode, RepositoryRole, TaskStatus
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from services import git_agent, git_ops, task_workspace
from services.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from services.git_credentials import GitlabApiAccess
from services.nodes.dispatch import execute_llm_node
from services.test_run_output import MCP_RESPONSE_BYTES
from tests.fakes import FakeClaudeAgentClient, make_result_message
from tests.git_support import GIT_AUTHOR_ARGS, run
from tests.test_git_ops import _clone_read_write
from tests.test_session_worker import _add_node, _make_task, _results, _run_worker
from tests.worker_support import SharedSession, WorkerEnv, init_bare_origin

WorkspaceValues = tuple[Path, Repository, TaskRepository, Path, Task]


@pytest.fixture(autouse=True)
def git_error_journal(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    journal = AsyncMock()
    monkeypatch.setattr(git_agent, "write_app_log", journal)
    return journal


@pytest_asyncio.fixture
async def git_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkspaceValues:
    return await workspace(tmp_path, monkeypatch)


async def invoke_tool(
    tools: dict[str, Any],
    name: str,
    args: dict[str, Any],
    guard: git_agent.GitPublicationGuard,
) -> dict[str, Any]:
    call_id = str(uuid.uuid4())
    guard.tool_started(call_id, "mcp__tracker-git__" + name, args)
    result: dict[str, Any] = await tools[name].handler(args)
    guard.tool_finished(call_id, error=bool(result.get("is_error")), content=result["content"])
    return result


async def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkspaceValues:
    origin, repository, binding, path = await _clone_read_write(tmp_path)
    task = Task(
        id=binding.task_id,
        code="RR-00001",
        title="Git",
        status=TaskStatus.IN_PROGRESS,
        current_permission_mode=PermissionMode.BYPASS_PERMISSIONS,
    )
    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
    return origin, repository, binding, path, task


async def operation(name: str, values: WorkspaceValues, **args: Any) -> dict[str, Any]:
    _, repository, binding, _, task = values
    return await git_agent.repository_operation(
        name,
        task=task,
        repository=repository,
        binding=binding,
        args=args,
    )


class TestRepositoryOperations:
    async def test_fetch_and_push(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        origin, _, binding, path, _ = values
        (path / "README.md").write_text("changed\n")
        head = run("git", "rev-parse", "HEAD", cwd=path).strip()
        result = await operation("fetch", values)
        assert result["head_sha"] == head
        assert (path / "README.md").read_text() == "changed\n"
        with pytest.raises(ConflictError, match="незакоммиченные"):
            await operation("push", values, expected_sha=head)
        run("git", "add", "README.md", cwd=path)
        run("git", *GIT_AUTHOR_ARGS, "commit", "-m", "change", cwd=path)
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        with pytest.raises(ConflictError, match="HEAD изменился"):
            await operation("push", values, expected_sha=head)
        assert (await operation("push", values, expected_sha=sha))["remote_sha"] == sha
        assert (await operation("push", values, expected_sha=sha))["remote_sha"] == sha
        assert (
            run("git", "rev-parse", f"refs/heads/{binding.branch_name}", cwd=origin).strip() == sha
        )

    @pytest.mark.parametrize("branch", ["dev", "release/2026-12", "feature/RR-99999"])
    async def test_push_other_branch_from_worktree(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        branch: str,
    ) -> None:
        origin, _, binding, path, _ = git_workspace
        head = run("git", "rev-parse", "HEAD", cwd=path).strip()
        worktree = tmp_path / "integration"
        run("git", "worktree", "add", "-b", branch, str(worktree), "HEAD", cwd=path)
        (worktree / "integration.txt").write_text("integration")
        run("git", "add", "integration.txt", cwd=worktree)
        run("git", *GIT_AUTHOR_ARGS, "commit", "-m", "integration", cwd=worktree)
        sha = run("git", "rev-parse", "HEAD", cwd=worktree).strip()
        result = await operation("push", git_workspace, expected_sha=sha, target_branch=branch)
        assert result == {"sha": sha, "remote_sha": sha, "branch": branch}
        assert run("git", "rev-parse", f"refs/heads/{branch}", cwd=origin).strip() == sha
        fetched = await operation("fetch", git_workspace, target_branch=branch)
        assert fetched["remote_sha"] == sha
        assert fetched["branch"] == branch
        assert run("git", "rev-parse", "HEAD", cwd=path).strip() == head
        assert run("git", "branch", "--show-current", cwd=path).strip() == binding.branch_name
        assert not (path / "integration.txt").exists()
        # Без lease переписывать историю другой ветки по-прежнему нельзя.
        with pytest.raises(git_ops.GitOperationError):
            await operation("push", git_workspace, expected_sha=head, target_branch=branch)
        assert run("git", "rev-parse", f"refs/heads/{branch}", cwd=origin).strip() == sha
        rewritten = await operation(
            "push",
            git_workspace,
            expected_sha=head,
            target_branch=branch,
            expected_remote_sha=sha,
        )
        assert rewritten["remote_sha"] == head
        # Даже fast-forward не должен пройти с устаревшим lease.
        with pytest.raises(git_ops.GitOperationError):
            await operation(
                "push",
                git_workspace,
                expected_sha=sha,
                target_branch=branch,
                expected_remote_sha=sha,
            )
        assert run("git", "rev-parse", f"refs/heads/{branch}", cwd=origin).strip() == head

    @pytest.mark.parametrize("previous", ["short", "-bad", "*", "a" * 39, "a" * 41])
    async def test_invalid_other_lease(
        self,
        git_workspace: WorkspaceValues,
        previous: str,
    ) -> None:
        head = run("git", "rev-parse", "HEAD", cwd=git_workspace[3]).strip()
        with pytest.raises(ValidationError, match="полный ожидаемый SHA"):
            await operation(
                "push",
                git_workspace,
                expected_sha=head,
                target_branch="dev",
                expected_remote_sha=previous,
            )

    @pytest.mark.parametrize("packed", [False, True])
    async def test_fetch_removes_deleted_target(
        self,
        git_workspace: WorkspaceValues,
        packed: bool,
    ) -> None:
        origin, _, binding, path, _ = git_workspace
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        for branch in ("dev", "release/keep"):
            await operation("push", git_workspace, target_branch=branch, expected_sha=sha)
        if packed:
            run("git", "pack-refs", "--all", "--prune", cwd=path)
        run("git", "update-ref", "-d", "refs/heads/dev", cwd=origin)
        fetched = await operation("fetch", git_workspace, target_branch="dev")
        assert fetched["remote_sha"] is None
        assert not run(
            "git", "for-each-ref", "--format=%(refname)", "refs/remotes/origin/dev", cwd=path
        ).strip()
        assert run("git", "rev-parse", "refs/remotes/origin/release/keep", cwd=path).strip() == sha
        assert run("git", "branch", "--show-current", cwd=path).strip() == binding.branch_name
        assert run("git", "rev-parse", "HEAD", cwd=path).strip() == sha

    async def test_fetch_failure_keeps_target(
        self, git_workspace: WorkspaceValues, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, _, _, path, _ = git_workspace
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        await operation("push", git_workspace, target_branch="dev", expected_sha=sha)
        monkeypatch.setattr(
            git_agent,
            "_remote_sha",
            AsyncMock(
                side_effect=git_ops.GitOperationError("git_timeout", "timeout", is_transient=True)
            ),
        )
        with pytest.raises(git_ops.GitOperationError):
            await operation("fetch", git_workspace, target_branch="dev")
        assert run("git", "rev-parse", "refs/remotes/origin/dev", cwd=path).strip() == sha

    @pytest.mark.parametrize("branch", ["-bad", "dev:main", "../dev", "dev\nmain"])
    @pytest.mark.parametrize("name", ["fetch", "push", "ensure_merge_request"])
    async def test_invalid_target_branch(
        self, git_workspace: WorkspaceValues, branch: str, name: str
    ) -> None:
        with pytest.raises(ValidationError, match="имя ветки"):
            await operation(name, git_workspace, target_branch=branch, expected_sha="a" * 40)

    async def test_other_branch_read_only(self, git_workspace: WorkspaceValues) -> None:
        git_workspace[2].role = RepositoryRole.READ_ONLY
        with pytest.raises(ForbiddenError, match="чтения"):
            await operation("push", git_workspace, target_branch="dev", expected_sha="a" * 40)

    async def test_read_only(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        values[2].role = RepositoryRole.READ_ONLY
        assert "base_sha" in await operation("fetch", values)
        with pytest.raises(ForbiddenError, match="чтения"):
            await operation("push", values, expected_sha="a" * 40)

    async def test_stale_branches(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        origin, _, _, path, _ = values
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        other = tmp_path / "other"
        run("git", "clone", str(origin), str(other), cwd=tmp_path)
        (other / "new").write_text("base changed")
        run("git", "add", "new", cwd=other)
        run("git", *GIT_AUTHOR_ARGS, "commit", "-m", "base change", cwd=other)
        run("git", "push", "origin", "main", cwd=other)
        with pytest.raises(ConflictError, match="актуальную базу"):
            await operation("push", values, expected_sha=sha)
        run("git", "rebase", "origin/main", cwd=path)
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        await operation("push", values, expected_sha=sha)
        branch = values[2].branch_name
        run("git", "checkout", "-b", branch, cwd=other)
        (other / "remote.txt").write_text("remote update")
        run("git", "add", "remote.txt", cwd=other)
        run("git", *GIT_AUTHOR_ARGS, "commit", "-m", "remote update", cwd=other)
        run("git", "push", "origin", branch, cwd=other)
        remote_sha = run("git", "rev-parse", "HEAD", cwd=other).strip()
        (path / "local.txt").write_text("local update")
        run("git", "add", "local.txt", cwd=path)
        run("git", *GIT_AUTHOR_ARGS, "commit", "-m", "local update", cwd=path)
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        with pytest.raises(git_ops.GitOperationError) as error:
            await operation("push", values, expected_sha=sha)
        assert error.value.code == "git_conflict"
        assert run("git", "rev-parse", f"refs/heads/{branch}", cwd=origin).strip() == remote_sha

    async def test_external_storage(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        _, repository, _, path, task = values
        (path / ".git" / "commondir").write_text("/tmp/external")
        with pytest.raises(ValidationError, match="Внешние"):
            git_agent.repository_path(task, repository)
        (path / ".git" / "commondir").unlink()
        (path / ".git" / "config").unlink()
        (path / ".git" / "config").symlink_to(tmp_path / "secret")
        with pytest.raises(ValidationError, match="Символические"):
            git_agent.repository_path(task, repository)

    async def test_read_without_api(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        values = git_workspace
        monkeypatch.setattr(
            git_agent,
            "gitlab_api_access",
            lambda _: SimpleNamespace(
                base_url="https://gitlab.example",
                token="secret",
            ),
        )
        api = AsyncMock(side_effect=AssertionError("Git check must not contact API"))
        monkeypatch.setattr(GitlabClient, "get_project", api)
        result = await operation("check_access", values, capability="git")
        assert result["git_read"] == "passed"
        assert result["git_write"] == "not_verified"
        api.assert_not_awaited()

    async def test_worktree_config(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        values = git_workspace
        origin, repository, _, path, _ = values
        expected = run("git", "rev-parse", "refs/heads/main", cwd=origin).strip()
        run("git", "config", "extensions.worktreeConfig", "true", cwd=path)
        (path / ".git" / "config.worktree").write_text(
            f'[url "{tmp_path / "missing-origin"}"]\n\tinsteadOf = {repository.git_url}\n'
        )
        result = await operation("fetch", values)
        assert result["base_sha"] == expected
        assert (
            run("git", "config", "--get", "remote.origin.url", cwd=path).strip()
            == repository.git_url
        )


class TestGitFailures:
    async def test_timeout_stops_process(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        process = AsyncMock()
        process.pid = 123456789
        process.returncode = None

        async def hang() -> tuple[bytes, bytes]:
            await asyncio.sleep(10)
            return b"", b""

        process.communicate.side_effect = hang
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
        monkeypatch.setattr(git_ops, "GIT_OPERATION_TIMEOUT_SECONDS", 0.01)
        killed = []
        monkeypatch.setattr(os, "killpg", lambda *args: killed.append(args))
        with pytest.raises(git_ops.GitOperationError) as error:
            await git_ops._run_git("fetch", cwd=tmp_path, env={})
        assert error.value.code == "git_timeout"
        assert error.value.is_transient
        assert killed
        process.wait.assert_awaited_once()

    @pytest.mark.parametrize(
        ("stderr", "code", "transient"),
        [
            (
                "fatal: could not read Username for https://secret.example",
                "git_authentication",
                False,
            ),
            ("remote: You are not allowed to push", "git_forbidden", False),
            ("! [rejected] non-fast-forward", "git_conflict", False),
            ("! [rejected] fetch first: /tmp/pytest-403/origin.git", "git_conflict", False),
            ("fatal: The requested URL returned error: 403", "git_forbidden", False),
            ("fatal: HTTP 403 Forbidden", "git_forbidden", False),
            ("fatal: HTTP/2 403 Forbidden", "git_forbidden", False),
            ("fatal: unknown error in /tmp/pytest-403/origin.git", "git_failed", False),
            ("Could not resolve host", "git_network", True),
        ],
    )
    def test_error_classification(
        self,
        stderr: str,
        code: str,
        transient: bool,
    ) -> None:
        error = git_ops.git_failure(stderr)
        assert error.code == code
        assert error.is_transient is transient
        assert "secret.example" not in error.message


class TestGitTools:
    async def test_foreign_repository(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = Task(id=uuid.uuid4(), code="RR-1", title="Git", status=TaskStatus.PAUSED)
        tools: dict[str, Any] = {}

        def capture(**kwargs: Any) -> McpSdkServerConfig:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        db = AsyncMock()
        db.get.return_value = task

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncMock]:
            yield db

        monkeypatch.setattr(git_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(git_agent, "async_session_factory", session)
        monkeypatch.setattr(git_agent, "load_task_repositories", AsyncMock(return_value=[]))
        await git_agent.build_git_tools(task)
        result = await tools["push"].handler(
            {"repository_id": str(uuid.uuid4()), "expected_sha": "a" * 40}
        )
        assert result["is_error"]
        assert json.loads(result["content"][0]["text"])["code"] == "not_found"

    @pytest.mark.parametrize(
        "status", [TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.REFINING]
    )
    async def test_records_push(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: TaskStatus,
    ) -> None:

        values = git_workspace
        _, repository, binding, path, task = values
        task.status = status
        binding.merge_status = MergeStatus.NOT_PUSHED
        tools: dict[str, Any] = {}

        def capture(**kwargs: Any) -> McpSdkServerConfig:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        db = AsyncMock()
        db.get.return_value = task

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncMock]:
            yield db

        @asynccontextmanager
        async def redis() -> AsyncIterator[object]:
            yield object()

        @asynccontextmanager
        async def lock(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
            assert kwargs["operation"] == "git_push"
            assert kwargs["task_id"] == task.id
            assert kwargs["ttl_seconds"] > git_agent.OPERATION_TIMEOUT_SECONDS
            yield

        monkeypatch.setattr(git_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(git_agent, "async_session_factory", session)
        monkeypatch.setattr(git_agent, "redis_connection", redis)
        monkeypatch.setattr(git_agent, "acquire_task_operation_lock", lock)
        monkeypatch.setattr(
            git_agent, "load_task_repositories", AsyncMock(return_value=[(binding, repository)])
        )
        guard = git_agent.GitPublicationGuard()
        await git_agent.build_git_tools(task, publication_guard=guard)
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        args = {"repository_id": str(repository.id), "expected_sha": sha}
        task.current_permission_mode = PermissionMode.PLAN
        denied = await invoke_tool(tools, "push", args, guard)
        assert denied["is_error"]
        assert binding.pushed_at is None
        assert guard.default_branches[str(repository.id)] == (
            binding.branch_name,
            binding.base_branch,
        )
        assert guard.error()
        task.current_permission_mode = PermissionMode.BYPASS_PERMISSIONS
        other = await tools["push"].handler({**args, "target_branch": "dev"})
        assert not other["is_error"], other
        assert binding.pushed_at is None
        assert binding.merge_status.value == MergeStatus.NOT_PUSHED.value
        db.commit.assert_not_awaited()
        result = await invoke_tool(tools, "push", args, guard)
        assert not result["is_error"], result
        assert guard.error() is None
        payload = json.loads(result["content"][0]["text"])
        assert payload["remote_sha"] == sha
        assert binding.merge_status is MergeStatus.PUSHED
        assert binding.pushed_at is not None
        db.commit.assert_awaited_once()
        binding.role = RepositoryRole.READ_ONLY
        assert (await invoke_tool(tools, "push", args, guard))["is_error"]
        task.status = TaskStatus.DONE
        assert (await tools["fetch"].handler({"repository_id": str(repository.id)}))["is_error"]

    def test_response_limit(self) -> None:
        result = git_agent._response({"log": "я" * MCP_RESPONSE_BYTES})
        assert result["is_error"]
        assert len(result["content"][0]["text"].encode()) < MCP_RESPONSE_BYTES


class TestPublicationGuard:
    @pytest.mark.parametrize("name", ["push", "ensure_merge_request"])
    @pytest.mark.parametrize("explicit_first", [False, True])
    def test_retry_normalizes_default_branches(self, name: str, explicit_first: bool) -> None:
        repository_id = str(uuid.uuid4())
        guard = git_agent.GitPublicationGuard(
            default_branches={repository_id: ("feature/RR-00001", "main")}
        )
        default = {"repository_id": repository_id}
        explicit = {**default, "target_branch": "feature/RR-00001"}
        if name == "ensure_merge_request":
            explicit.update(source_branch="feature/RR-00001", target_branch="main")
        first, retry = (explicit, default) if explicit_first else (default, explicit)
        guard.record(name, first, git_agent._error_response(code="git_timeout", message="timeout"))
        assert guard.error()
        guard.record(name, retry, git_agent._response({"status": "passed"}))
        assert guard.error() is None

    def test_separate_branch_results(self) -> None:
        guard = git_agent.GitPublicationGuard()
        args = {"repository_id": str(uuid.uuid4()), "target_branch": "dev"}
        guard.record(
            "push", args, git_agent._error_response(code="git_conflict", message="conflict")
        )
        guard.record(
            "push",
            {**args, "target_branch": "release/1"},
            git_agent._response({"status": "passed"}),
        )
        assert guard.error()
        guard.record("push", args, git_agent._response({"status": "passed"}))
        assert guard.error() is None

    async def test_failed_publication(self) -> None:

        guard = git_agent.GitPublicationGuard()
        args = {"repository_id": str(uuid.uuid4())}

        async def fail() -> None:
            guard.record(
                "push",
                args,
                git_agent._response(
                    {"error": "Нет доступа", "code": "git_authentication"},
                    error=True,
                ),
            )

        client = FakeClaudeAgentClient(messages_per_query=[[make_result_message()]], on_query=fail)
        session = ClaudeCodeSession(client=client, publication_guard=guard)
        outcome = await execute_llm_node(session, "publish")
        assert not outcome.success
        assert outcome.operation_failed
        assert "Нет доступа" in (outcome.error_message or "")
        assert not outcome.is_transient

        async def recover() -> None:
            await fail()
            guard.record("push", args, git_agent._response({"sha": "a" * 40}))

        client = FakeClaudeAgentClient(
            messages_per_query=[[make_result_message()]], on_query=recover
        )
        session = ClaudeCodeSession(client=client, publication_guard=guard)
        assert (await execute_llm_node(session, "publish")).success

    def test_repository_failures(self) -> None:
        guard = git_agent.GitPublicationGuard()
        one, two = str(uuid.uuid4()), str(uuid.uuid4())
        failed = git_agent._response({"error": "Запись запрещена"}, error=True)
        guard.record("push", {"repository_id": one}, failed)
        guard.record("push", {"repository_id": two}, git_agent._response({"sha": "a" * 40}))
        assert guard.error()
        guard.record("check_access", {"repository_id": one}, failed)
        guard.record("push", {"repository_id": one}, git_agent._response({"sha": "a" * 40}))
        assert guard.error() is None
        guard.record("ensure_merge_request", {"repository_id": one}, failed)
        guard.reset()
        assert guard.error() is None


class TestMergeRequest:
    async def test_explicit_mr_branches(
        self,
        git_workspace: WorkspaceValues,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, _, binding, path, _ = git_workspace
        sha = run("git", "rev-parse", "HEAD", cwd=path).strip()
        await operation("push", git_workspace, target_branch="dev", expected_sha=sha)
        monkeypatch.setattr(
            git_agent,
            "gitlab_api_access",
            lambda _: SimpleNamespace(base_url="https://gitlab.example", token="secret"),
        )
        create = AsyncMock(
            return_value={
                "sha": sha,
                "iid": 439,
                "web_url": "https://gitlab.example/p/-/merge_requests/439",
                "target_branch": "main",
            }
        )
        monkeypatch.setattr(GitlabClient, "ensure_merge_request", create)
        result = await operation(
            "ensure_merge_request",
            git_workspace,
            source_branch="dev",
            target_branch="main",
            expected_sha=sha,
            title="Dev",
            description="Changelog",
        )
        assert result["iid"] == 439
        assert create.call_args.kwargs["source_branch"] == "dev"
        assert create.call_args.kwargs["target_branch"] == "main"
        assert binding.branch_name != "dev"
        with pytest.raises(ConflictError, match="Удалённая ветка"):
            await operation(
                "ensure_merge_request",
                git_workspace,
                source_branch="dev",
                target_branch="main",
                expected_sha="a" * 40,
                title="Dev",
                description="",
            )
        create.assert_awaited_once()
        with pytest.raises(ValidationError, match="должны различаться"):
            await operation(
                "ensure_merge_request",
                git_workspace,
                source_branch="dev",
                target_branch="dev",
                expected_sha=sha,
            )

    async def test_verified_revision(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        values = git_workspace
        sha = run("git", "rev-parse", "HEAD", cwd=values[3]).strip()
        with pytest.raises(ConflictError, match="Удалённая ветка"):
            await operation(
                "ensure_merge_request",
                values,
                expected_sha=sha,
                title="Title",
                description="Description",
            )
        await operation("push", values, expected_sha=sha)
        with pytest.raises(ValidationError, match="API не настроен"):
            await operation(
                "ensure_merge_request",
                values,
                expected_sha=sha,
                title="Title",
                description="Description",
            )
        monkeypatch.setattr(
            git_agent,
            "gitlab_api_access",
            lambda _: SimpleNamespace(
                base_url="https://gitlab.example",
                token="secret",
            ),
        )
        create = AsyncMock(
            return_value={
                "sha": sha,
                "iid": 7,
                "web_url": "https://gitlab.example/p/-/merge_requests/7",
                "target_branch": "main",
            }
        )
        monkeypatch.setattr(GitlabClient, "ensure_merge_request", create)
        result = await operation(
            "ensure_merge_request",
            values,
            expected_sha=sha,
            title="Title",
            description="Description",
        )
        assert result["sha"] == sha
        assert result["url"].endswith("/7")
        assert create.call_args.kwargs["target_branch"] == values[2].base_branch
        create.return_value["sha"] = "0" * 40
        with pytest.raises(ConflictError, match="MR не соответствует"):
            await operation(
                "ensure_merge_request",
                values,
                expected_sha=sha,
                title="Title",
                description="Description",
            )


class TestSessionGit:
    async def test_publishes_pipeline(
        self,
        db_session: AsyncSession,
        worker_env: WorkerEnv,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        origin = init_bare_origin(tmp_path)
        task = await _make_task(db_session, status=TaskStatus.QUEUED, origin=origin)
        await _add_node(db_session, task, order_index=0, pause_after=False)
        tools: dict[str, Any] = {}

        def capture(**kwargs: Any) -> McpSdkServerConfig:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        @asynccontextmanager
        async def redis() -> AsyncIterator[Redis]:
            yield redis_client

        monkeypatch.setattr(git_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(git_agent, "async_session_factory", lambda: SharedSession(db_session))
        monkeypatch.setattr(git_agent, "redis_connection", redis)
        monkeypatch.setattr(
            git_agent,
            "gitlab_api_access",
            lambda _: GitlabApiAccess(
                base_url="https://gitlab.example",
                token="test-only",
            ),
        )
        mr = AsyncMock()
        monkeypatch.setattr(GitlabClient, "ensure_merge_request", mr)
        observed: list[dict[str, Any]] = []

        async def agent() -> None:
            options = worker_env.options[-1]
            assert isinstance(options.mcp_servers, dict)
            assert "tracker-git" in options.mcp_servers
            prompt = options.system_prompt
            assert isinstance(prompt, dict) and prompt["type"] == "preset"
            assert "readiness" in prompt.get("append", "")
            ready = await tools["readiness"].handler({})
            report = json.loads(ready["content"][0]["text"])
            assert report["repositories"][0]["git_read"] == "passed"
            assert report["intentional_pauses"] == []
            repository_id = report["repositories"][0]["repository_id"]
            repo = worker_env.repos_root / task.code / "backend"
            (repo / "feature.txt").write_text("result\n")
            run("git", "add", "feature.txt", cwd=repo)
            run("git", *GIT_AUTHOR_ARGS, "commit", "-m", "change", cwd=repo)
            sha = run("git", "rev-parse", "HEAD", cwd=repo).strip()
            for name, args in [
                ("fetch", {"repository_id": repository_id}),
                ("push", {"repository_id": repository_id, "expected_sha": sha}),
            ]:
                result = await tools[name].handler(args)
                assert not result["is_error"], result
            mr.return_value = {
                "iid": 7,
                "sha": sha,
                "target_branch": "main",
                "web_url": "https://gitlab.example/p/-/merge_requests/7",
            }
            result = await tools["ensure_merge_request"].handler(
                {
                    "repository_id": repository_id,
                    "expected_sha": sha,
                    "title": "Title",
                    "description": "Description",
                }
            )
            assert not result["is_error"], result
            observed.append(json.loads(result["content"][0]["text"]))

        worker_env.client = FakeClaudeAgentClient(messages_per_query=_results(1), on_query=agent)
        await _run_worker(task)
        await db_session.refresh(task)
        assert task.status is TaskStatus.DONE
        assert observed[0]["url"].endswith("/7")
        assert (
            run("git", "rev-parse", f"refs/heads/feature/{task.code}", cwd=origin).strip()
            == observed[0]["sha"]
        )
        mr.assert_awaited_once()

    async def test_push_deadline(
        self,
        git_workspace: WorkspaceValues,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        values = git_workspace
        _, repository, binding, _, task = values
        events: list[str] = []

        @asynccontextmanager
        async def lock(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
            events.append("locked")
            try:
                yield
            finally:
                events.append("released")

        async def hang(**kwargs: Any) -> None:
            try:
                await asyncio.sleep(10)
            finally:
                events.append("cancelled")

        monkeypatch.setattr(task_workspace, "acquire_task_operation_lock", lock)
        monkeypatch.setattr(task_workspace, "GIT_PUSH_LOCK_TTL_SECONDS", 30.01)
        monkeypatch.setattr(
            task_workspace,
            "load_task_repositories",
            AsyncMock(return_value=[(binding, repository)]),
        )
        monkeypatch.setattr(task_workspace, "push_task_repository", hang)
        with pytest.raises(TimeoutError):
            await task_workspace.push_task_workspace(
                AsyncMock(),
                task=task,
                repos_root=tmp_path / "repos",
                redis_client=AsyncMock(),
            )
        assert events == ["locked", "cancelled", "released"]


class TestPlanningGitAccess:
    @pytest.mark.parametrize("capability", ["git", "merge_request"])
    async def test_access_check_keeps_repository_guard(
        self,
        git_workspace: WorkspaceValues,
        monkeypatch: pytest.MonkeyPatch,
        capability: str,
    ) -> None:
        _, repository, binding, _, task = git_workspace
        task.current_permission_mode = PermissionMode.PLAN
        db = AsyncMock()
        execute = AsyncMock(return_value={"git_read": "passed", "git_write": "not_verified"})

        @asynccontextmanager
        async def redis() -> AsyncIterator[AsyncMock]:
            yield AsyncMock()

        @asynccontextmanager
        async def lock(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
            yield

        monkeypatch.setattr(git_agent, "redis_connection", redis)
        monkeypatch.setattr(git_agent, "acquire_task_operation_lock", lock)
        monkeypatch.setattr(git_agent, "repository_operation", execute)
        args = {"repository_id": str(repository.id), "capability": capability}
        result = await git_agent._execute_operation(
            db=db,
            current=task,
            repositories=[(binding, repository)],
            name="check_access",
            args=args,
        )
        assert json.loads(result["content"][0]["text"])["git_read"] == "passed"
        execute.assert_awaited_once()
        db.commit.assert_not_awaited()
        execute.reset_mock()
        with pytest.raises(NotFoundError):
            await git_agent._execute_operation(
                db=db, current=task, repositories=[], name="check_access", args=args
            )
        with pytest.raises(ForbiddenError):
            await git_agent._execute_operation(
                db=db, current=task, repositories=[(binding, repository)], name="push", args=args
            )
        execute.assert_not_awaited()
