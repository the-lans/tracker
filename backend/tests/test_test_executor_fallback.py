"""
Переходы между исполнителями не скрывают падения тестов и не зацикливаются.
"""

import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient

from clients.gitlab import GitlabAccessDeniedError, GitlabRequestRejectedError
from db.models.enums import TaskStatus
from db.models.test_runs import TestRun
from services import gitlab_test_runs, test_executor_fallback
from services.errors import ConflictError, ExternalServiceError
from services.gitlab_test_contract import RemoteCheck
from services.local_full_checks import freeze_remote_source, full_command, missing_test_only
from services.task_workspace import task_repos_path
from services.test_attempts import restart_attempt
from services.test_command_checks import (
    CommandCheckRequest,
    create_command_run,
    create_profile_check,
)
from services.test_profile_types import TestProfile as Profile
from services.test_runs import cancel_task_runs, run_directory
from tasks import test_runs as tasks
from tests.gitlab_test_support import create_remote_run, job, remote_state
from tests.test_plan_mode import _non_closing_session_factory


@pytest.fixture
async def fallback_env(
    gitlab_environment: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    env = gitlab_environment
    env.repository.test_profile = {
        **env.repository.test_profile,
        "local_runner": "session",
        "commands": {"unit": "printf unit", "lint": "printf lint", "integration": "printf broker"},
    }
    source = Path(task_repos_path(env.task)) / env.repository.name
    (source / ".git").mkdir(parents=True)
    (source / "README.md").write_text("smoke\n")
    monkeypatch.setattr(test_executor_fallback, "repository_path", lambda *_: source)
    monkeypatch.setattr(
        test_executor_fallback, "async_session_factory", _non_closing_session_factory(env.db)
    )
    env.dispatched = Mock()
    monkeypatch.setattr(test_executor_fallback, "dispatch_test", env.dispatched)
    monkeypatch.setattr(gitlab_test_runs, "dispatch_test", env.dispatched)
    monkeypatch.setattr("services.test_dispatch.dispatch_test", env.dispatched)
    env.source = source
    await env.db.commit()
    return env


class TestForward:
    @pytest.mark.parametrize("mode,without_config", [("local", False), ("auto", True)])
    async def test_full_local_selection(
        self, fallback_env: SimpleNamespace, mode: str, without_config: bool
    ) -> None:
        env = fallback_env
        env.repository.test_profile = {
            **env.repository.test_profile,
            "full_runner": mode,
            "gitlab": None if without_config else env.repository.test_profile["gitlab"],
        }
        await env.db.commit()
        key = uuid.uuid4()
        args = dict(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=key,
        )
        run = await gitlab_test_runs.create_gitlab_run(**args)
        assert run.provider == "tracker" and run.check == "unit_lint"
        assert "printf unit" in run.profile["commands"]["unit_lint"]
        assert "printf lint" in run.profile["commands"]["unit_lint"]
        assert remote_state(run)["fallback_reason"]
        assert (await gitlab_test_runs.create_gitlab_run(**args)).id == run.id
        env.client.start_test_pipeline.assert_not_awaited()

    @pytest.mark.parametrize("check", ["unit_lint", "integration"])
    @pytest.mark.parametrize("shared", [False, True])
    async def test_local_services(
        self,
        fallback_env: SimpleNamespace,
        check: str,
        shared: bool,
    ) -> None:
        env = fallback_env
        env.repository.test_profile = {
            **env.repository.test_profile,
            "full_runner": "local",
            "services": ["postgres", "redis"],
            "shared_services": shared,
        }
        await env.db.commit()
        run = await gitlab_test_runs.create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check=check,
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        assert run.profile["shared_services"] is shared
        assert run.provider == "tracker"
        assert run.profile["services"] == ["postgres", "redis"]
        assert run.profile["start_dependencies"][check] is True
        assert run.profile["environment"]["POSTGRES_HOST"] == "test-postgres"
        assert "test-redis" in run.profile["environment"]["TEST_REDIS_URL"]
        request = run.profile["command_request"]
        assert request["services"] == ["postgres", "redis"]
        assert request["start_dependencies"] is False
        env.client.start_test_pipeline.assert_not_awaited()

    @pytest.mark.parametrize("check", ["unit_lint", "integration"])
    @pytest.mark.parametrize("services", [[], ["postgres", "redis"]])
    async def test_empty_pipeline_switches(
        self,
        fallback_env: SimpleNamespace,
        check: str,
        services: list[str],
    ) -> None:
        env = fallback_env
        env.repository.test_profile = {**env.repository.test_profile, "services": services}
        await env.db.commit()
        env.client.test_pipelines.return_value = []
        env.client.start_test_pipeline.side_effect = GitlabRequestRejectedError(
            "The resulting pipeline would have been empty", 400
        )
        run = await gitlab_test_runs.create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check=check,
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        assert not await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.profile["services"] == services
        assert run.profile["command_request"]["services"] == services
        assert run.profile["command_request"]["start_dependencies"] is False
        assert run.provider == "tracker" and run.status == "queued"
        assert remote_state(run)["executor_switches"] == 1
        assert "GitLab TEST_PROFILE" not in run.profile["commands"][check]
        assert run.profile["command_request"]["check"] == check
        assert run.attempts[-1]["status"] == "ci_error"
        assert "pipeline пуст" in remote_state(run)["fallback_reason"]
        env.dispatched.assert_called_once()
        assert not await test_executor_fallback.fallback_to_gitlab(run.id)

    async def test_missing_jobs_switches(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        env.client.test_pipelines.return_value = []
        env.client.test_jobs.return_value = []
        run = await create_remote_run(env)
        assert not await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.provider == "tracker" and remote_state(run)["executor_switches"] == 1

    @pytest.mark.parametrize("case", ["failed_test", "access", "gitlab_only", "partial_success"])
    async def test_no_fallback_for_real_failure(
        self, fallback_env: SimpleNamespace, case: str
    ) -> None:
        env = fallback_env
        if case == "failed_test":
            env.client.test_jobs.return_value = [job(status="failed"), job("lint")]
        elif case == "access":
            env.client.test_pipelines.side_effect = GitlabAccessDeniedError("token rejected")
        elif case == "gitlab_only":
            env.repository.test_profile = {**env.repository.test_profile, "full_runner": "gitlab"}
            await env.db.commit()
            env.client.test_pipelines.return_value = []
            env.client.start_test_pipeline.side_effect = GitlabRequestRejectedError(
                "The resulting pipeline would have been empty", 400
            )
        else:
            env.client.test_pipelines.return_value = []
            env.client.test_jobs.return_value = [job()]
        run = await create_remote_run(env)
        await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.provider == "gitlab"
        env.dispatched.assert_not_called()

    async def test_missing_contract(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        env.client.test_pipelines.return_value = []
        env.client.repository_file.side_effect = None
        env.client.repository_file.return_value = b"build:\n  script: echo normal-ci\n"
        run = await create_remote_run(env)
        assert not await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.provider == "tracker" and run.status == "queued"
        assert "не подтверждена" in remote_state(run)["fallback_reason"]
        env.client.start_test_pipeline.assert_not_awaited()
        assert all(call.args[2] == "a" * 40 for call in env.client.repository_file.await_args_list)

    async def test_uses_original_snapshot(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        env.client.test_pipelines.return_value = []
        env.client.start_test_pipeline.side_effect = GitlabRequestRejectedError(
            "The resulting pipeline would have been empty", 400
        )
        run = await create_remote_run(env)
        original_snapshot = remote_state(run)["local_revision"]
        (env.source / "README.md").write_text("new code after request")
        await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.provider == "tracker" and run.revision == original_snapshot
        assert (run_directory(env.task, run.id) / "checkpoint/README.md").read_text() == "smoke\n"

    async def test_stops_before_post(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        env.client.test_pipelines.return_value = []
        run = await create_remote_run(env)

        async def stop(_project: int, _ref: str) -> dict[str, Any]:
            await cancel_task_runs(env.db, env.task.id)
            return {"commit": {"id": "a" * 40}, "protected": False}

        env.client.branch.side_effect = stop
        assert not await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "cancelled"
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_snapshot_needs_no_second_api_call(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        env.client.get_project.side_effect = [
            {"id": 33},
            ExternalServiceError("Temporary GitLab 503", is_transient=True),
        ]
        env.client.test_pipelines.return_value = []
        env.client.repository_file.side_effect = None
        env.client.repository_file.return_value = None
        run = await create_remote_run(env)
        assert remote_state(run)["local_revision"]
        env.client.get_project.assert_awaited_once()
        assert not await gitlab_test_runs.poll_remote(run.id)
        await env.db.refresh(run)
        assert run.provider == "tracker" and run.status == "queued"
        assert "не подтверждена" in remote_state(run)["fallback_reason"]
        env.client.start_test_pipeline.assert_not_awaited()

    @pytest.mark.parametrize("change", ["dirty", "head"])
    async def test_rejects_changed_snapshot(
        self,
        fallback_env: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        change: str,
    ) -> None:
        env = fallback_env
        copied = False

        async def freeze(*args: Any) -> str:
            nonlocal copied
            revision = await freeze_remote_source(*args)
            copied = True
            return revision

        async def git(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
            if args[0] == "status":
                return 0, " M README.md" if copied and change == "dirty" else "", ""
            return 0, ("b" if copied and change == "head" else "a") * 40, ""

        monkeypatch.setattr(gitlab_test_runs, "freeze_remote_source", freeze)
        monkeypatch.setattr(gitlab_test_runs, "_run_git", git)
        run = await create_remote_run(env)
        assert not remote_state(run).get("local_revision")
        assert "недоступен" in remote_state(run)["warning"]


class TestReverse:
    async def local_failure(self, env: SimpleNamespace) -> TestRun:
        run = await create_profile_check(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit",
            idempotency_key=uuid.uuid4(),
        )
        run.status, run.cleanup_status, run.exit_code = "check_error", "done", 127
        run.logs = "sh: go: not found"
        await env.db.commit()
        return run

    async def test_switches_to_full_test_only_and_preserves_history(
        self, fallback_env: SimpleNamespace
    ) -> None:
        env = fallback_env
        run = await self.local_failure(env)
        assert await test_executor_fallback.fallback_to_gitlab(run.id)
        await env.db.refresh(run)
        assert run.provider == "gitlab" and run.check == "unit_lint"
        assert run.attempts[-1]["exit_code"] == 127
        remote = RemoteCheck.model_validate(run.remote)
        assert remote.executor_switches == 1 and remote.original_check == "unit"
        assert remote.fallback_reason is not None
        assert "полный набор" in remote.fallback_reason
        assert remote.state == "explicit_retry"
        assert (
            await create_profile_check(
                db=env.db,
                task=env.task,
                repository_id=env.repository.id,
                check="unit",
                idempotency_key=run.idempotency_key,
            )
        ).id == run.id
        env.dispatched.assert_called_once()
        assert not await test_executor_fallback.fallback_to_gitlab(run.id)

    @pytest.mark.parametrize(
        "case",
        ["failed", "cancelled", "cleanup", "changed", "unmapped", "loop", "summary", "unpublished"],
    )
    async def test_no_unsafe_reverse(
        self, fallback_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        env = fallback_env
        run = await self.local_failure(env)
        if case == "failed":
            run.status, run.exit_code = "failed", 1
        elif case == "cancelled":
            run.cancel_requested = True
        elif case == "cleanup":
            run.cleanup_status = "failed"
        elif case == "changed":
            (env.source / "README.md").write_text("new code")
        elif case == "unmapped":
            run.profile = {**run.profile, "command_request": {}}
        elif case == "loop":
            run.remote = {"executor_switches": 1}
        elif case == "summary":
            run.execution_result = {"pytest_summary": {"failed": 1}}
        else:

            async def unpublished(*args: Any) -> str:
                raise ConflictError("Сначала выполните push")

            monkeypatch.setattr(gitlab_test_runs, "published_revision", unpublished)
        await env.db.commit()
        assert not await test_executor_fallback.fallback_to_gitlab(run.id)
        await env.db.refresh(run)
        assert run.provider == "tracker"
        env.dispatched.assert_not_called()
        if case in {"changed", "unpublished"}:
            assert "не выполнено" in remote_state(run)["fallback_warning"]

    @pytest.mark.parametrize("recovers", [True, False])
    async def test_retries_preflight(
        self, fallback_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, recovers: bool
    ) -> None:
        env = fallback_env
        run = await TestReverse().local_failure(env)
        error = ExternalServiceError("Temporary GitLab 503", is_transient=True)
        published = AsyncMock(side_effect=[error, "a" * 40] if recovers else error)
        monkeypatch.setattr(gitlab_test_runs, "published_revision", published)
        monkeypatch.setattr(test_executor_fallback, "PREFLIGHT_RETRY_SECONDS", 0)
        assert await test_executor_fallback.fallback_to_gitlab(run.id) is recovers
        await env.db.refresh(run)
        assert published.await_count == (2 if recovers else 3)
        assert run.provider == ("gitlab" if recovers else "tracker")
        if not recovers:
            assert run.status == "check_error"
            assert "Повторить" in remote_state(run)["fallback_warning"]
            assert not await test_executor_fallback.fallback_to_gitlab(run.id)
            assert published.await_count == 3
            restart_attempt(run)
            assert run.remote is not None
            assert "fallback_blocked" not in run.remote
            assert "fallback_preflight_attempts" not in run.remote

    async def test_stops_during_preflight(
        self, fallback_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = fallback_env
        run = await TestReverse().local_failure(env)

        async def stop(*args: Any) -> str:
            await cancel_task_runs(env.db, env.task.id)
            env.task.status = TaskStatus.PAUSED
            await env.db.commit()
            return "a" * 40

        monkeypatch.setattr(gitlab_test_runs, "published_revision", stop)
        assert not await test_executor_fallback.fallback_to_gitlab(run.id)
        await env.db.refresh(run)
        assert run.cancel_requested and run.provider == "tracker"
        assert not remote_state(run)["fallback_pending"]
        env.dispatched.assert_not_called()
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_allows_passed_unit(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        run = await TestReverse().local_failure(env)
        run.logs = "sh: golangci-lint: not found\nTRACKER_FULL_EXIT unit=0 lint=127"
        run.execution_result = {"pytest_summary": {"passed": 3, "failed": 0, "errors": 0}}
        await env.db.commit()
        assert await test_executor_fallback.fallback_to_gitlab(run.id)
        await env.db.refresh(run)
        assert run.provider == "gitlab"

    @pytest.mark.parametrize("cleanup_status", ["done", "pending", "failed"])
    async def test_stops_before_handoff(
        self,
        fallback_env: SimpleNamespace,
        cleanup_status: str,
    ) -> None:
        env = fallback_env
        run = await self.local_failure(env)
        run.cleanup_status = cleanup_status
        await env.db.commit()
        original_status, original_logs = run.status, run.logs
        await cancel_task_runs(env.db, env.task.id)
        env.task.status = TaskStatus.PAUSED
        run.cleanup_status = "done"
        await env.db.commit()
        assert run.cancel_requested
        assert (run.status, run.logs) == (original_status, original_logs)
        assert not await test_executor_fallback.fallback_to_gitlab(run.id)
        assert not await gitlab_test_runs.poll_remote(run.id)
        env.dispatched.assert_not_called()
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_stops_completed_check_via_api(
        self,
        fallback_env: SimpleNamespace,
        authed_client: AsyncClient,
    ) -> None:
        env = fallback_env
        run = await self.local_failure(env)
        response = await authed_client.post(f"/tasks/{env.task.id}/test-runs/{run.id}/stop")
        assert response.status_code == 200
        assert response.json()["cancel_requested"]
        await env.db.refresh(run)
        assert not await test_executor_fallback.fallback_to_gitlab(run.id)
        env.client.start_test_pipeline.assert_not_awaited()

    @pytest.mark.parametrize("source", ["agent", "manual"])
    async def test_allows_new_request_on_pause(
        self,
        fallback_env: SimpleNamespace,
        source: str,
    ) -> None:
        env = fallback_env
        stopped = await self.local_failure(env)
        await cancel_task_runs(env.db, env.task.id)
        env.task.status = TaskStatus.PAUSED
        await env.db.commit()
        run = await create_profile_check(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="lint",
            source=source,
            idempotency_key=uuid.uuid4(),
        )
        assert run.id != stopped.id and not run.cancel_requested
        run.status, run.cleanup_status, run.exit_code = "check_error", "done", 127
        run.logs = "sh: golangci-lint: not found"
        await env.db.commit()
        assert await test_executor_fallback.fallback_to_gitlab(run.id)
        await env.db.refresh(stopped)
        assert stopped.cancel_requested

    async def test_allows_explicit_retry(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        run = await self.local_failure(env)
        await cancel_task_runs(env.db, env.task.id)
        env.task.status = TaskStatus.PAUSED
        await env.db.commit()
        request = CommandCheckRequest.model_validate(
            {
                **run.profile["command_request"],
                "idempotency_key": uuid.uuid4(),
                "retry": True,
            }
        )
        repeated = await create_command_run(env.db, task=env.task, request=request)
        assert not repeated.cancel_requested and repeated.status == "queued"


class TestLocalCommands:
    @pytest.mark.parametrize("unit,lint,expected", [(0, 0, 0), (1, 0, 1), (0, 2, 2), (1, 127, 127)])
    def test_runs_both_checks(self, tmp_path: Path, unit: int, lint: int, expected: int) -> None:
        profile = Profile(
            commands={
                "unit": f"echo unit >> result; exit {unit}",
                "lint": f"echo lint >> result; exit {lint}",
            }
        )
        result = subprocess.run(["sh", "-c", full_command(profile, "unit_lint")], cwd=tmp_path)
        assert result.returncode == expected
        assert (tmp_path / "result").read_text().splitlines() == ["unit", "lint"]

    @pytest.mark.parametrize("check", ["unit", "lint"])
    def test_preserves_errexit(self, check: str) -> None:
        profile = Profile(commands={"unit": "true", "lint": "true"})
        profile.commands[check] = "set -e\nfalse\nprintf SHOULD_NOT_RUN"
        result = subprocess.run(
            ["sh", "-c", full_command(profile, "unit_lint")], capture_output=True, text=True
        )
        assert result.returncode == 1
        assert "SHOULD_NOT_RUN" not in result.stdout


class TestPipelineErrors:
    @pytest.mark.parametrize(
        "error,expected",
        [
            (GitlabRequestRejectedError("The resulting pipeline would have been empty", 400), True),
            (GitlabRequestRejectedError("Pipeline filtered out by workflow rules", 400), True),
            (GitlabRequestRejectedError("invalid ref", 400), False),
            (
                GitlabRequestRejectedError("The resulting pipeline would have been empty", 403),
                False,
            ),
            (GitlabAccessDeniedError("token rejected"), False),
        ],
    )
    def test_recognizes_missing_pipeline(self, error: Exception, expected: bool) -> None:
        assert missing_test_only(error) is expected


class TestMissingTool:
    @pytest.mark.parametrize(
        "status,code,text,summary,expected",
        [
            ("check_error", 127, "sh: go: not found", None, True),
            ("failed", 1, "/usr/bin/python: No module named pytest", None, True),
            (
                "failed",
                1,
                'cgo: C compiler "gcc" not found: exec: "gcc": executable file not found',
                None,
                True,
            ),
            ("failed", 1, "AssertionError: expected 1", None, False),
            ("failed", 1, "ModuleNotFoundError: No module named application", None, False),
            ("check_error", 127, "sh: go: not found", {"failed": 1}, False),
            ("check_error", 127, "sh: go: not found", {"passed": 2}, True),
        ],
    )
    def test_classifies_missing_tool(
        self, status: str, code: int, text: str, summary: Any, expected: bool
    ) -> None:
        run = TestRun(
            status=status, exit_code=code, logs=text, execution_result={"pytest_summary": summary}
        )
        assert test_executor_fallback.missing_local_tool(run) is expected

    @pytest.mark.parametrize(
        "text",
        [
            "sh: go: not found\nTRACKER_FULL_EXIT unit=1 lint=127",
            "--- FAIL: TestFeature\nsh: golangci-lint: not found",
            "AssertionError: expected 1\nsh: lint: not found",
        ],
    )
    def test_preserves_failed_check(self, text: str) -> None:
        run = TestRun(status="check_error", exit_code=127, logs=text)
        assert not test_executor_fallback.missing_local_tool(run)


class TestWorkerRecovery:
    async def test_handoff(
        self, fallback_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = fallback_env
        run = await TestReverse().local_failure(env)

        async def execute(_run_id: uuid.UUID) -> None:
            assert _run_id == run.id

        monkeypatch.setattr(tasks, "execute_run", execute)
        monkeypatch.setattr(tasks, "async_session_factory", _non_closing_session_factory(env.db))
        await tasks._execute(run.id)
        await env.db.refresh(run)
        assert run.provider == "gitlab" and run.status == "queued"
        env.dispatched.assert_called_once()

    @pytest.mark.parametrize("attempts,cancelled", [(1, False), (3, False), (1, True)])
    async def test_resumes_preflight(
        self,
        fallback_env: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        attempts: int,
        cancelled: bool,
    ) -> None:
        env = fallback_env
        run = await TestReverse().local_failure(env)
        run.status = "retrying"
        run.cancel_requested = cancelled
        run.remote = {
            "fallback_pending": True,
            "fallback_original_status": "check_error",
            "fallback_preflight_attempts": attempts,
        }
        await env.db.commit()
        execute = AsyncMock()
        monkeypatch.setattr(tasks, "execute_run", execute)
        monkeypatch.setattr(tasks, "async_session_factory", _non_closing_session_factory(env.db))
        await tasks._execute(run.id)
        execute.assert_not_awaited()
        await env.db.refresh(run)
        assert run.provider == ("gitlab" if attempts < 3 and not cancelled else "tracker")
        assert not remote_state(run).get("fallback_pending")
        if attempts == 3 or cancelled:
            assert run.status == "check_error"


class TestCancellationHistory:
    async def test_skips_history_payloads(self, fallback_env: SimpleNamespace) -> None:
        env = fallback_env
        active = await create_remote_run(env)
        logs = "x" * 1_000_000
        ids = [uuid.uuid4() for _ in range(4)]
        rows = [
            dict(
                id=run_id,
                task_id=env.task.id,
                repository_id=env.repository.id,
                idempotency_key=uuid.uuid4(),
                check="unit",
                provider="tracker",
                source="agent",
                profile=env.repository.test_profile,
                repository_name=env.repository.name,
                status="passed" if index == 3 else "check_error",
                cleanup_status="done",
                logs=logs,
                report_files=[],
                cancel_requested=False,
            )
            for index, run_id in enumerate(ids)
        ]
        await env.db.execute(sa.insert(TestRun), rows)
        await env.db.commit()
        connection = await env.db.connection()
        engine = connection.sync_connection.engine
        statements: list[str] = []

        def record_sql(*args: Any) -> None:
            statement = args[2]
            if statement.lstrip().startswith("UPDATE test_runs"):
                statements.append(statement)

        sa.event.listen(engine, "before_cursor_execute", record_sql)
        try:
            for _ in range(2):
                env.dispatched.reset_mock()
                await cancel_task_runs(env.db, env.task.id)
                env.dispatched.assert_called_once()
                assert env.dispatched.call_args.args[0].id == active.id
        finally:
            sa.event.remove(engine, "before_cursor_execute", record_sql)
        assert len(statements) == 2
        for statement in statements:
            returning = statement.lower().partition("returning")[2]
            assert returning
            assert all(
                f"test_runs.{field}" not in returning
                for field in (
                    "logs",
                    "profile",
                    "execution_result",
                    "resource_usage",
                    "report_files",
                )
            )
        history = (
            await env.db.execute(
                sa.select(
                    TestRun.id, TestRun.cancel_requested, sa.func.octet_length(TestRun.logs)
                ).where(TestRun.id.in_(ids))
            )
        ).all()
        assert len(history) == len(ids)
        for run_id, cancelled, log_bytes in history:
            assert cancelled is (run_id != ids[-1])
            assert log_bytes == len(logs)
