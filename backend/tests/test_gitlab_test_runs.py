import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from clients.agent_permissions import ToolDecision
from clients.codex_agent import CodexRuntime, CodexRuntimeConfig
from clients.gitlab import GitlabAccessDeniedError
from db.models.test_runs import TestRun
from services import test_agent
from services.errors import ConflictError, ExternalServiceError, ValidationError
from services.gitlab_test_contract import RemoteCheck
from services.gitlab_test_logs import remote_log_page
from services.gitlab_test_runs import create_gitlab_run, poll_remote, retry_remote
from services.gitlab_test_runs import test_client as real_gitlab_test_client
from services.maintenance import MAINTENANCE_KEY
from services.test_run_queries import due_gitlab_runs
from services.test_runs import cancel_task_runs, execute_node_check
from tests.gitlab_test_support import SHA, job, pipeline, remote_state
from tests.gitlab_test_support import create_remote_run as create
from tests.test_plan_mode import _non_closing_session_factory


class TestPipelineDiscovery:
    async def test_test_only_profile_does_not_adopt_normal_pipeline(
        self, gitlab_environment: Any
    ) -> None:
        env = gitlab_environment
        config = env.config.model_copy(
            update={
                "jobs": env.config.jobs.model_copy(
                    update={"preparation": [], "unit": [], "lint": [], "integration": []}
                )
            }
        )
        env.repository.test_profile = {"gitlab": config.model_dump(), "local_runner": "session"}
        await env.db.commit()
        env.client.test_pipeline_variables = AsyncMock(return_value={})
        env.client.start_test_pipeline.return_value = pipeline(id=43)
        env.client.test_pipeline.return_value = pipeline(id=43)
        run = await create(env)
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed"
        assert remote_state(run)["pipeline_id"] == 43
        assert remote_state(run)["contract"] == "test_only"
        env.client.start_test_pipeline.assert_awaited_once_with(
            33, "feature/test", "unit_lint", "test-only-v1.7.0"
        )
        assert all(call.args[1] == 43 for call in env.client.test_jobs.await_args_list)

    @pytest.mark.parametrize("check", ["unit_lint", "integration"])
    @pytest.mark.parametrize("profile", [None, {"commands": {"unit": "true"}}])
    async def test_missing_both_runners_does_not_launch_checks(
        self,
        gitlab_environment: Any,
        check: str,
        profile: dict[str, Any] | None,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = profile
        await env.db.commit()
        with pytest.raises(ValidationError, match="полного локального"):
            await create_gitlab_run(
                db=env.db,
                task=env.task,
                repository_id=env.repository.id,
                check=check,
                source="agent",
                idempotency_key=uuid.uuid4(),
            )
        assert (
            await env.db.scalar(
                sa.select(sa.func.count())
                .select_from(TestRun)
                .where(TestRun.task_id == env.task.id)
            )
            == 0
        )
        env.client.start_test_pipeline.assert_not_awaited()
        env.client.branch.assert_not_awaited()

    async def test_reuses_revision(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        first = await create(env)
        second = await create(env)
        assert first.id == second.id
        assert first.provider == "gitlab" and first.revision == SHA
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_adopts_pipeline(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        run = await create(env)
        assert await poll_remote(run.id) is False
        await env.db.refresh(run)
        assert run.status == "passed" and run.exit_code == 0
        assert remote_state(run)["pipeline_id"] == 42 and not remote_state(run)["owned"]
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_ignores_deploy_failure(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipeline.return_value = pipeline(status="failed")
        env.client.test_jobs.return_value += [job("deploy", id=100, status="failed")]
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed"

    async def test_running_check_stays_active(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_jobs.return_value = [
            job(status="running", started_at=datetime.now(UTC).isoformat()),
            job("lint"),
        ]
        run = await create(env)
        assert await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "running" and run.next_attempt_at is not None

    async def test_starts_missing_profile(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipelines.return_value = []
        run = await create(env)
        await poll_remote(run.id)
        env.client.start_test_pipeline.assert_awaited_once_with(
            33, "feature/test", "unit_lint", "test-only-v1.7.0"
        )
        await env.db.refresh(run)
        assert remote_state(run)["owned"]

    @pytest.mark.parametrize("existing_pipeline", [False, True])
    async def test_integration_test_only(
        self, gitlab_environment: Any, existing_pipeline: bool
    ) -> None:
        env = gitlab_environment
        profile = dict(env.repository.test_profile)
        profile["gitlab"] = {
            **profile["gitlab"],
            "jobs": {**profile["gitlab"]["jobs"], "integration": []},
        }
        env.repository.test_profile = profile
        env.client.test_pipelines.return_value = [pipeline()] if existing_pipeline else []
        env.client.test_pipeline_variables.return_value["TEST_PROFILE"] = "integration"
        env.client.test_jobs.return_value = [job("test:integration")]
        await env.db.commit()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="integration",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )

        assert not await poll_remote(run.id)
        await env.db.refresh(run)

        assert run.status == "passed" and run.error is None
        assert remote_state(run)["contract"] == "test_only"
        assert remote_state(run)["pipeline_id"] == 42
        assert [item["name"] for item in remote_state(run)["jobs"]] == ["test:integration"]
        if existing_pipeline:
            env.client.start_test_pipeline.assert_not_awaited()
        else:
            env.client.start_test_pipeline.assert_awaited_once_with(
                33, "feature/test", "integration", "test-only-v1.7.0"
            )

    async def test_empty_contract(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        profile = dict(env.repository.test_profile)
        profile["gitlab"] = {
            **profile["gitlab"],
            "test_only_jobs": {
                **profile["gitlab"]["test_only_jobs"],
                "integration": [],
            },
        }
        env.repository.test_profile = profile
        env.client.test_pipelines.return_value = []
        await env.db.commit()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="integration",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )

        assert not await poll_remote(run.id)
        await env.db.refresh(run)

        assert run.status == "check_error"
        assert run.error == "Интеграционные тесты не предусмотрены"
        assert remote_state(run)["contract"] == "test_only"

    async def test_post_timeout_does_not_repeat_post(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipelines.return_value = []
        env.client.start_test_pipeline.side_effect = ExternalServiceError(
            "timeout", is_transient=True
        )
        run = await create(env)
        assert await poll_remote(run.id)
        env.client.test_pipelines.return_value = [
            pipeline(created_at=datetime.now(UTC).isoformat())
        ]
        await env.db.refresh(run)
        run.next_attempt_at = None
        await env.db.commit()
        await poll_remote(run.id)
        assert env.client.start_test_pipeline.await_count == 1
        await env.db.refresh(run)
        assert run.status == "passed"

    async def test_repeated_delivery_before_due_does_not_poll(
        self, gitlab_environment: Any
    ) -> None:
        env = gitlab_environment
        env.client.test_jobs.return_value = [job(status="pending"), job("lint")]
        run = await create(env)
        await poll_remote(run.id)
        calls = env.client.test_pipeline.await_count
        assert not await poll_remote(run.id)
        assert env.client.test_pipeline.await_count == calls

    async def test_preserves_result_on_report_timeout(
        self,
        gitlab_environment: Any,
    ) -> None:
        env = gitlab_environment
        env.client.test_report_summary.side_effect = TimeoutError()
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed" and remote_state(run)["warning"]

    async def test_waits_for_pending_pipeline(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipelines.return_value = [pipeline(status="pending")]
        env.client.test_jobs.return_value = []
        env.client.test_pipeline.return_value = pipeline(status="pending")
        run = await create(env)
        assert await poll_remote(run.id)
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_uses_test_only_mapping(
        self,
        gitlab_environment: Any,
    ) -> None:
        env = gitlab_environment
        profile = dict(env.repository.test_profile)
        profile["gitlab"] = {
            **profile["gitlab"],
            "jobs": {
                "unit": ["backend-checks"],
                "lint": ["backend-checks"],
            },
        }
        env.repository.test_profile = profile
        env.client.test_pipelines.return_value = []
        await env.db.commit()
        run = await create(env)
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed" and remote_state(run)["contract"] == "test_only"

    async def test_rejects_old_contract(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipeline_variables.return_value = {
            "TEST_ONLY": "1",
            "TEST_PROFILE": "unit_lint",
            "TEST_CONFIGURATION_VERSION": "old",
        }
        env.client.test_contract.return_value = {"version": 1, "configuration_version": "old"}
        run = await create(env)
        await poll_remote(run.id)
        env.client.start_test_pipeline.assert_awaited_once()

    async def test_waits_for_mr_contract(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipeline_variables.return_value = {}
        env.client.test_jobs.return_value = [job(status="running"), job("lint")]
        env.client.test_pipeline.return_value = pipeline(status="running")
        run = await create(env)
        assert await poll_remote(run.id)
        env.client.start_test_pipeline.assert_not_awaited()
        await env.db.refresh(run)
        assert remote_state(run)["version_pending"]
        env.client.test_jobs.return_value = [job(), job("lint")]
        env.client.test_pipeline.return_value = pipeline()
        run.next_attempt_at = None
        await env.db.commit()
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed" and not remote_state(run)["version_pending"]


class TestCancellation:
    async def test_rejects_wrong_sha(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipelines.return_value = []
        env.client.start_test_pipeline.return_value = pipeline(sha="b" * 40)
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "ci_error"
        env.client.cancel_test_pipeline.assert_awaited_once_with(33, 42)

    async def test_detaches_shared_pipeline(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        run = await create(env)
        run.remote = {**remote_state(run), "pipeline_id": 42}
        run.cancel_requested = True
        await env.db.commit()
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "cancelled" and remote_state(run)["warning"]
        env.client.cancel_test_pipeline.assert_not_awaited()

    async def test_owned_cancel_waits_for_confirmation(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        run = await create(env)
        run.remote = {**remote_state(run), "pipeline_id": 42, "owned": True}
        run.cancel_requested = True
        await env.db.commit()
        env.client.test_pipeline.return_value = pipeline(status="running")
        assert await poll_remote(run.id)
        env.client.test_pipeline.return_value = pipeline(status="canceled")
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "cancelled"
        assert env.client.cancel_test_pipeline.await_count == 1

    async def test_retries_wrong_sha_cancel(
        self,
        gitlab_environment: Any,
    ) -> None:
        env = gitlab_environment
        env.client.test_pipelines.return_value = []
        env.client.start_test_pipeline.return_value = pipeline(sha="b" * 40)
        env.client.cancel_test_pipeline.side_effect = [
            ExternalServiceError("temporary", is_transient=True),
            None,
        ]
        run = await create(env)
        assert await poll_remote(run.id)
        await env.db.refresh(run)
        assert remote_state(run)["stop_error"]
        run.next_attempt_at = None
        await env.db.commit()
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert env.client.cancel_test_pipeline.await_count == 2
        assert run.status == "ci_error"

    async def test_stop_bypasses_retry_after(
        self,
        gitlab_environment: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env = gitlab_environment
        run = await create(env)
        run.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
        run.heartbeat_at = datetime.now(UTC)
        await env.db.commit()
        sent: list[uuid.UUID] = []
        monkeypatch.setattr(
            "services.test_dispatch.dispatch_test", lambda item: sent.append(item.id)
        )
        await cancel_task_runs(env.db, env.task.id)
        assert sent == [run.id]
        due = (await env.db.scalars(due_gitlab_runs(datetime.now(UTC)))).all()
        assert [item.id for item in due] == [run.id]


class TestRetries:
    async def test_retry_uses_same_card_and_keeps_history(
        self, gitlab_environment: Any, monkeypatch: Any
    ) -> None:
        env = gitlab_environment
        monkeypatch.setattr("services.test_dispatch.dispatch_test", lambda _: None)
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        previous_id = run.id
        await retry_remote(env.db, run)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.id == previous_id and len(run.attempts) == 1
        env.client.start_test_pipeline.assert_awaited_once()

    async def test_resumes_observation(self, gitlab_environment: Any, monkeypatch: Any) -> None:
        env = gitlab_environment
        monkeypatch.setattr("services.test_dispatch.dispatch_test", lambda _: None)
        run = await create(env)
        run.remote = {**remote_state(run), "pipeline_id": 42}
        run.status = "ci_error"
        await env.db.commit()
        env.client.test_pipeline.return_value = pipeline(status="running")
        await retry_remote(env.db, run)
        assert run.status == "running" and not run.attempts
        env.client.start_test_pipeline.assert_not_awaited()

    @pytest.mark.parametrize("previous_status", ["cancelled", "timed_out", "ci_error"])
    async def test_resumed_observation_survives_next_poll(
        self, gitlab_environment: Any, previous_status: str
    ) -> None:
        env = gitlab_environment
        run = await create(env)
        old_request = datetime.now(UTC) - timedelta(hours=3)
        run.remote = {
            **remote_state(run),
            "pipeline_id": 42,
            "requested_at": old_request.isoformat(),
            "stop_started_at": old_request.isoformat(),
            "stop_error": "Previous failure" if previous_status == "ci_error" else None,
        }
        run.status = previous_status
        run.cancel_requested = previous_status == "cancelled"
        await env.db.commit()
        env.client.test_pipeline.return_value = pipeline(status="running")
        env.client.test_jobs.return_value = [
            job(status="running", started_at=datetime.now(UTC).isoformat()),
            job("lint"),
        ]
        await retry_remote(env.db, run)
        assert not run.cancel_requested
        restored = RemoteCheck.model_validate(run.remote)
        assert datetime.fromisoformat(restored.requested_at) > old_request
        assert restored.stop_started_at is None and restored.stop_error is None
        assert await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "running"
        env.client.start_test_pipeline.assert_not_awaited()
        env.client.cancel_test_pipeline.assert_not_awaited()

    async def test_remote_api_uses_common_history(
        self, gitlab_environment: Any, authed_client: Any, monkeypatch: Any
    ) -> None:
        env = gitlab_environment
        monkeypatch.setattr("api.tasks.test_runs.dispatch_test", lambda _: None)
        body = {
            "repository_id": str(env.repository.id),
            "scope": "full",
            "check": "unit_lint",
            "idempotency_key": str(uuid.uuid4()),
        }
        created = await authed_client.post(f"/tasks/{env.task.id}/test-runs", json=body)
        assert created.status_code == 201
        run = created.json()
        assert run["provider"] == "gitlab" and run["revision"] == SHA
        again = await authed_client.post(
            f"/tasks/{env.task.id}/test-runs", json={**body, "idempotency_key": str(uuid.uuid4())}
        )
        assert again.json()["id"] == run["id"]
        rows = (await authed_client.get(f"/tasks/{env.task.id}/test-runs")).json()
        assert len(rows) == 1 and rows[0]["remote"]["sha"] == SHA
        stopped = await authed_client.post(f"/tasks/{env.task.id}/test-runs/{run['id']}/stop")
        assert stopped.json()["cancel_requested"]

    async def test_retries_rejected_post(
        self, gitlab_environment: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("services.test_dispatch.dispatch_test", lambda _: None)
        env = gitlab_environment
        env.client.test_pipelines.return_value = []
        env.client.start_test_pipeline.side_effect = GitlabAccessDeniedError("403")
        run = await create(env)
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "ci_error" and remote_state(run)["post_started_at"] is None
        env.client.start_test_pipeline.side_effect = None
        await retry_remote(env.db, run)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed"
        assert env.client.start_test_pipeline.await_count == 2

    async def test_refreshes_external_retry(
        self,
        gitlab_environment: Any,
    ) -> None:
        env = gitlab_environment
        env.client.test_jobs.return_value = [job(status="failed"), job("lint")]
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "failed"
        env.client.test_jobs.return_value = [job(id=101), job("lint")]
        repeated = await create(env)
        assert repeated.id == run.id and repeated.status == "queued"
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed" and run.attempts[0]["status"] == "failed"
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_remote_retry_respects_maintenance(
        self,
        gitlab_environment: Any,
        authed_client: Any,
        redis_client: Any,
    ) -> None:
        env = gitlab_environment
        run = await create(env)
        run.status = "failed"
        await env.db.commit()
        await redis_client.set(MAINTENANCE_KEY, "1")
        try:
            result = await authed_client.post(f"/tasks/{env.task.id}/test-runs/{run.id}/retry")
            assert result.status_code == 503
            await env.db.refresh(run)
            assert run.status == "failed" and not run.attempts
        finally:
            await redis_client.delete(MAINTENANCE_KEY)


class TestAdmission:
    async def test_unpublished_revision_is_rejected(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.branch.return_value = {"commit": {"id": "b" * 40}}
        with pytest.raises(ConflictError):
            await create(env)

    async def test_replays_original_request(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        key = uuid.uuid4()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=key,
        )
        env.client.branch.reset_mock()
        env.repository.test_profile = {}
        await env.db.commit()
        replay = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=key,
        )
        assert replay.id == run.id
        env.client.branch.assert_not_awaited()

    async def test_rejects_changed_repository(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        run = await create(env)
        remote = RemoteCheck.model_validate(run.remote)
        env.repository.git_url = "https://another.example/group/shop.git"
        with pytest.raises(ValidationError, match="Адрес или учётные"):
            async with real_gitlab_test_client(env.repository, remote):
                pytest.fail("Запрос не должен отправляться другому серверу")

    async def test_rejects_changed_api(
        self,
        gitlab_environment: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env = gitlab_environment
        run = await create(env)
        remote = RemoteCheck.model_validate(run.remote)
        remote.api_url = "https://original.example"
        monkeypatch.setattr(
            "services.gitlab_test_runs.gitlab_api_access",
            lambda _: SimpleNamespace(base_url="https://changed.example", token="fake"),
        )
        with pytest.raises(ValidationError, match="Адрес GitLab API"):
            async with real_gitlab_test_client(env.repository, remote):
                pytest.fail("Запрос не должен отправляться другому API")


class TestExecutionRoutes:
    async def test_full_ci_has_two_profiles_without_llm_agents(
        self, gitlab_environment: Any, monkeypatch: Any
    ) -> None:
        env = gitlab_environment
        monkeypatch.setattr(test_agent, "dispatch_test", lambda _: None)
        monkeypatch.setattr(
            test_agent, "ci_agent_route", AsyncMock(side_effect=AssertionError("LLM must not run"))
        )
        first = await test_agent.create_ci_runs(
            env.db, task=env.task, repository_id=env.repository.id, key=uuid.uuid4()
        )
        second = await test_agent.create_ci_runs(
            env.db, task=env.task, repository_id=env.repository.id, key=uuid.uuid4()
        )
        assert {item["check"] for item in first} == {"unit_lint", "integration"}
        assert {item["id"] for item in first} == {item["id"] for item in second}

    async def test_full_node_uses_gitlab_executor(
        self,
        gitlab_environment: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env = gitlab_environment
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        monkeypatch.setattr(
            "services.test_runs.async_session_factory", _non_closing_session_factory(env.db)
        )
        creator = AsyncMock(return_value=run)
        monkeypatch.setattr("services.gitlab_test_runs.create_gitlab_run", creator)
        monkeypatch.setattr("services.test_dispatch.dispatch_test", lambda _: None)
        db: Any = SimpleNamespace(
            get=AsyncMock(side_effect=[SimpleNamespace(task_id=env.task.id), env.task])
        )
        key = uuid.uuid4()
        node: Any = SimpleNamespace(test_repository_id=env.repository.id, test_check="unit")
        result = await execute_node_check(db=db, node=node, node_log_id=key)
        assert result[0]
        assert creator.await_args is not None
        assert creator.await_args.kwargs["source"] == "node"
        assert creator.await_args.kwargs["idempotency_key"] == key


class TestCoverageResults:
    @pytest.mark.parametrize("job_status", ["failed", "success"])
    async def test_coverage_only_requires_final_structured_result(
        self, gitlab_environment: Any, job_status: str
    ) -> None:
        env = gitlab_environment
        env.client.test_jobs.return_value = [
            job(
                status=job_status,
                failure_reason="script_failure" if job_status == "failed" else None,
            ),
            job("lint"),
        ]
        env.client.coverage_only_result.side_effect = None
        env.client.coverage_only_result.return_value = {
            "version": 1,
            "result": "coverage_only",
            "completed": True,
            "passed": 24,
            "failed": 0,
            "errors": 0,
        }
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed"
        assert run.execution_result is not None
        assert run.execution_result["pytest_summary"]["coverage_failed"] is True

    async def test_failed_lint_is_not_hidden_by_coverage_artifact(
        self, gitlab_environment: Any
    ) -> None:
        env = gitlab_environment
        env.client.test_jobs.return_value = [
            job(),
            job("lint", status="failed", failure_reason="script_failure"),
        ]
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "failed"
        env.client.coverage_only_result.assert_not_awaited()


class TestRemoteLogs:
    async def test_log_cannot_read_foreign_job(
        self, gitlab_environment: Any, authed_client: Any
    ) -> None:
        env = gitlab_environment
        run = await create(env)
        await poll_remote(run.id)
        response = await authed_client.get(
            f"/tasks/{env.task.id}/test-runs/{run.id}/gitlab/jobs/999/log"
        )
        assert response.status_code == 404

    async def test_remote_log_is_available_to_agent(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_trace = AsyncMock(return_value=b"tests passed")
        run = await create(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        page = await remote_log_page(env.db, run, offset="0", limit="8192", version="")
        assert page["source"] == "gitlab" and "tests passed" in page["logs"]

    async def test_mcp_reads_remote_job_logs(
        self,
        gitlab_environment: Any,
        gitlab_tools: dict[str, Any],
    ) -> None:
        env = gitlab_environment
        env.client.test_trace = AsyncMock(return_value=b"remote pytest completed")
        run = await create(env)
        await poll_remote(run.id)
        result = await gitlab_tools["read_check_log"].handler(
            {
                "run_id": str(run.id),
                "offset": "0",
                "limit": "8192",
                "version": "",
            }
        )
        assert not result.get("is_error"), result
        page = json.loads(result["content"][0]["text"])
        assert page["source"] == "gitlab" and "remote pytest completed" in page["logs"]


class TestReportSecrets:
    async def test_masks_before_persisting_and_returning(
        self, gitlab_environment: Any, authed_client: Any
    ) -> None:
        env = gitlab_environment
        repository_secret = "repository-private-value"
        api_secret = "api-private-value"
        env.repository.test_profile = {
            **env.repository.test_profile,
            "environment": {"PASSWORD": repository_secret},
        }
        await env.db.commit()
        env.client.log_environment = lambda values: {**values, "API_TOKEN": api_secret}
        env.client.test_jobs.return_value = [job(status="failed"), job("lint")]
        env.client.test_report_summary.return_value = {
            "test_suites": [
                {
                    "name": "unit",
                    "build_ids": [1],
                    "failed_count": 1,
                    "total_count": 1,
                    "success_count": 0,
                }
            ]
        }
        env.client.test_report.return_value = {
            "test_suites": [
                {
                    "name": "unit",
                    "test_cases": [
                        {
                            "name": f"test_{repository_secret}_{api_secret}",
                            "status": "failed",
                            "system_output": "x" * 1990 + repository_secret + api_secret,
                        }
                    ],
                }
            ]
        }
        run = await create(env)
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        report = remote_state(run)["report"]
        assert "***" in report["failures"][0]["system_output"]
        assert repository_secret not in json.dumps(run.remote)
        assert api_secret not in json.dumps(run.remote)
        result = await authed_client.get(f"/tasks/{env.task.id}/test-runs/{run.id}")
        assert result.status_code == 200 and result.json()["status"] == "failed"
        assert repository_secret not in result.text and api_secret not in result.text


class TestLegacyToolContract:
    @pytest.mark.parametrize("scope", [None, "full", "targeted", "private-secret"])
    async def test_old_session_reaches_shared_runner_without_duplicate(
        self,
        *,
        gitlab_environment: Any,
        gitlab_tools: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
        scope: str | None,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {**env.repository.test_profile, "commands": {"unit": "true"}}
        await env.db.commit()
        monkeypatch.setattr(test_agent, "dispatch_test", lambda _: None)
        host = gitlab_tools["run_check"]
        runtime = CodexRuntime(
            CodexRuntimeConfig(
                cwd=str(tmp_path),
                config_dir=tmp_path,
                cli_path=None,
                env={},
                authorize=AsyncMock(return_value=ToolDecision(True)),
                resume="existing-session",
                host_tools={"mcp__tracker-tests__run_check": host},
            )
        )
        runtime._loop = asyncio.get_running_loop()
        arguments = {
            "repository_id": str(env.repository.id),
            "check": "unit",
            "idempotency_key": str(uuid.uuid4()),
        }
        if scope is not None:
            arguments["scope"] = scope
        params = {"tool": next(iter(runtime._tool_names)), "arguments": arguments}
        first = await asyncio.to_thread(runtime._request, "item/tool/call", params)
        if scope == "private-secret":
            assert not first["success"]
            text = first["contentItems"][0]["text"]
            assert "scope" in text and "private-secret" not in text
            assert await env.db.scalar(sa.select(sa.func.count()).select_from(TestRun)) == 0
            await runtime.close()
            return
        assert first["success"], first
        repeated = await asyncio.to_thread(runtime._request, "item/tool/call", params)
        assert repeated["success"], repeated
        result = json.loads(first["contentItems"][0]["text"])
        assert json.loads(repeated["contentItems"][0]["text"])["id"] == result["id"]
        assert result["provider"] == ("tracker" if scope == "targeted" else "gitlab")
        assert await env.db.scalar(sa.select(sa.func.count()).select_from(TestRun)) == 1
        if scope != "targeted":
            assert not await poll_remote(uuid.UUID(result["id"]))
            row = await env.db.get(TestRun, uuid.UUID(result["id"]))
            await env.db.refresh(row)
            assert row.status == "passed"
        await runtime.close()
