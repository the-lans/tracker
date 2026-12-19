"""
Повторная сверка GitLab сохраняет результат и идентичность попытки.
"""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from clients.gitlab import GitlabRequestRejectedError
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services.errors import ExternalServiceError
from services.gitlab_test_runs import create_gitlab_run, poll_remote, refresh_remote_result
from tests.gitlab_test_support import create_remote_run, job, pipeline, remote_state
from tests.test_gitlab_test_concurrency import concurrent_repository as concurrent_repository


async def poll_again(db: AsyncSession, run: TestRun) -> bool:
    await db.refresh(run)
    run.next_attempt_at = None
    await db.commit()
    return await poll_remote(run.id)


@pytest.fixture(params=["mr", "adopted", "owned"])
async def pending_preparation(
    gitlab_environment: Any,
    request: pytest.FixtureRequest,
) -> Any:
    env = gitlab_environment
    mode = request.param
    env.client.test_pipelines.return_value = [] if mode == "owned" else [pipeline(status="pending")]
    if mode == "mr":
        env.client.test_pipeline_variables.return_value = {}
    env.client.start_test_pipeline.return_value = pipeline(status="pending")
    env.client.test_pipeline.return_value = pipeline(status="pending")
    env.client.test_jobs.return_value = []
    env.run = await create_remote_run(env)
    assert await poll_remote(env.run.id)
    env.posts_before_failure = env.client.start_test_pipeline.await_count
    env.client.test_pipeline.return_value = pipeline(status="failed")
    return env


class TestPipelineContracts:
    async def test_adopts_existing_test_only(self, gitlab_environment: Any) -> None:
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
        await env.db.commit()
        run = await create_remote_run(env)
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed" and remote_state(run)["contract"] == "test_only"
        env.client.start_test_pipeline.assert_not_awaited()

    async def test_pending_version_shows_progress(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipeline_variables.return_value = {}
        env.client.test_pipeline.return_value = pipeline(status="running")
        env.client.test_jobs.return_value = [
            job(status="running", started_at=datetime.now(UTC).isoformat()),
            job("lint"),
        ]
        run = await create_remote_run(env)
        assert await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "running"
        assert remote_state(run)["version_pending"]
        assert remote_state(run)["last_success_at"]

    @pytest.mark.parametrize("preparation_status", ["failed", "success"])
    async def test_finished_mr_without_jobs(
        self,
        gitlab_environment: Any,
        preparation_status: str,
    ) -> None:
        env = gitlab_environment
        env.client.test_pipeline_variables.return_value = {}
        env.client.test_pipelines.return_value = [pipeline(status="pending")]
        env.client.test_pipeline.return_value = pipeline(status="pending")
        env.client.test_jobs.return_value = []
        run = await create_remote_run(env)
        assert await poll_remote(run.id)
        env.client.test_pipeline.return_value = pipeline(status=preparation_status)
        env.client.test_jobs.return_value = [job("build:test", status=preparation_status)]
        watching = await poll_again(env.db, run)
        await env.db.refresh(run)
        if preparation_status == "failed":
            assert not watching and run.status == "ci_error"
        else:
            assert watching and remote_state(run)["pipeline_id"] is None
            env.client.test_jobs.return_value = [job(), job("lint")]
            assert not await poll_again(env.db, run)
            await env.db.refresh(run)
            assert run.status == "passed"
            env.client.start_test_pipeline.assert_awaited_once()


class TestExternalRetry:
    async def test_old_report_cannot_fail_new_jobs(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_jobs.return_value = [job(status="failed"), job("lint")]
        run = await create_remote_run(env)
        await poll_remote(run.id)
        await env.db.refresh(run)
        run.remote = {
            **remote_state(run),
            "report": {"failed_count": 1, "error_count": 0, "success_count": 1},
        }
        await env.db.commit()
        env.client.test_jobs.return_value = [job(id=101), job("lint", id=102)]
        assert await refresh_remote_result(env.db, run)
        assert remote_state(run)["report"] is None
        env.client.test_report_summary.side_effect = ExternalServiceError(
            "temporary", is_transient=True
        )
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "passed" and remote_state(run)["report"] is None

    @pytest.mark.parametrize("observed_ids", [(101, 102), (51, 52), (1, 2)])
    @pytest.mark.parametrize("current_status", ["passed", "failed", "cancelled"])
    async def test_stale_refresh_is_a_noop(
        self,
        concurrent_repository: Any,
        gitlab_environment: Any,
        observed_ids: tuple[int, int],
        current_status: str,
    ) -> None:
        factory, task_id, repository_id = concurrent_repository
        env = gitlab_environment
        async with factory() as first, factory() as second:
            task = await first.get(Task, task_id)
            assert task is not None
            original = await create_gitlab_run(
                db=first,
                task=task,
                repository_id=repository_id,
                check="unit_lint",
                source="agent",
                idempotency_key=uuid.uuid4(),
            )
            original.status = "failed"
            original.remote = {
                **remote_state(original),
                "pipeline_id": 42,
                "jobs": [job(status="failed"), job("lint")],
            }
            await first.commit()
            stale = await second.get(TestRun, original.id)
            assert stale is not None
            requested = asyncio.Event()
            updated = asyncio.Event()

            async def delayed_jobs(*args: Any) -> list[dict[str, Any]]:
                requested.set()
                await updated.wait()
                return [
                    job(
                        id=observed_ids[0], status="failed" if observed_ids == (1, 2) else "success"
                    ),
                    job("lint", id=observed_ids[1]),
                ]

            async def newer_result() -> None:
                await requested.wait()
                try:
                    original.status = current_status
                    original.cancel_requested = current_status == "cancelled"
                    original.attempts = [{"status": "failed"}]
                    original.remote = {
                        **remote_state(original),
                        "jobs": [
                            job(
                                id=101, status="success" if current_status == "passed" else "failed"
                            ),
                            job("lint", id=102),
                        ],
                    }
                    await first.commit()
                finally:
                    updated.set()

            env.client.test_jobs.side_effect = delayed_jobs
            refreshed, _ = await asyncio.wait_for(
                asyncio.gather(refresh_remote_result(second, stale), newer_result()),
                timeout=10,
            )
            assert not refreshed
            assert stale.status == current_status and len(stale.attempts) == 1
            assert stale.cancel_requested is (current_status == "cancelled")
            assert [entry["id"] for entry in remote_state(stale)["jobs"]] == [101, 102]


class TestUnavailableJobs:
    @pytest.mark.parametrize("job_status", ["manual", "skipped"])
    async def test_unavailable_job_selects_test_only(
        self, gitlab_environment: Any, job_status: str
    ) -> None:
        env = gitlab_environment
        env.client.test_pipeline_variables.return_value = {}
        env.client.test_pipelines.return_value = [pipeline(status="pending")]
        env.client.test_pipeline.return_value = pipeline(status="pending")
        env.client.test_jobs.return_value = []
        run = await create_remote_run(env)
        assert await poll_remote(run.id)
        env.client.test_pipeline.return_value = pipeline(status="manual")
        env.client.test_jobs.return_value = [job(status=job_status), job("lint")]
        assert await poll_again(env.db, run)
        await env.db.refresh(run)
        assert remote_state(run)["pipeline_id"] is None


class TestPreparationFailures:
    @pytest.mark.parametrize("dependent_status", ["skipped", "manual", "pending"])
    async def test_failure_does_not_restart_pipeline(
        self,
        pending_preparation: Any,
        dependent_status: str,
    ) -> None:
        env = pending_preparation
        run = env.run
        env.client.test_jobs.return_value = [
            job("build:test", id=10, status="failed"),
            job(status=dependent_status),
            job("lint", status=dependent_status),
        ]
        assert not await poll_again(env.db, run)
        await env.db.refresh(run)
        assert run.status == "ci_error" and remote_state(run)["pipeline_id"] == 42
        assert not await poll_remote(run.id)
        assert env.client.start_test_pipeline.await_count == env.posts_before_failure

    async def test_real_test_failure_remains_failed(self, gitlab_environment: Any) -> None:
        env = gitlab_environment
        env.client.test_pipeline.return_value = pipeline(status="failed")
        env.client.test_jobs.return_value = [
            job("build:test", id=10, status="failed"),
            job(status="failed"),
            job("lint"),
        ]
        run = await create_remote_run(env)
        assert not await poll_remote(run.id)
        await env.db.refresh(run)
        assert run.status == "failed"
        env.client.start_test_pipeline.assert_not_awaited()


class TestMixedPreparationResults:
    @pytest.mark.parametrize("unit_status", ["skipped", "manual", "pending", "canceled", "missing"])
    async def test_lint_success_does_not_hide_missing_tests(
        self,
        pending_preparation: Any,
        unit_status: str,
    ) -> None:
        env = pending_preparation
        env.client.test_contract.side_effect = GitlabRequestRejectedError("not found", 404)
        env.client.test_jobs.return_value = [job("build:test", id=10, status="failed"), job("lint")]
        if unit_status != "missing":
            env.client.test_jobs.return_value.append(job(status=unit_status))
        assert not await poll_again(env.db, env.run)
        await env.db.refresh(env.run)
        assert env.run.status == "ci_error" and remote_state(env.run)["pipeline_id"] == 42
        assert env.client.start_test_pipeline.await_count == env.posts_before_failure
        env.client.test_contract.assert_not_awaited()

    @pytest.mark.parametrize("unit_status", ["success", "failed"])
    async def test_running_tests_finish_without_restart(
        self,
        pending_preparation: Any,
        unit_status: str,
    ) -> None:
        env = pending_preparation
        env.client.test_jobs.return_value = [
            job("build:test", id=10, status="failed"),
            job(status="running"),
            job("lint"),
        ]
        assert await poll_again(env.db, env.run)
        await env.db.refresh(env.run)
        assert env.run.status == "running" and remote_state(env.run)["pipeline_id"] == 42
        env.client.test_jobs.return_value[1] = job(status=unit_status)
        assert not await poll_again(env.db, env.run)
        await env.db.refresh(env.run)
        assert env.run.status == ("passed" if unit_status == "success" else "failed")
        assert env.client.start_test_pipeline.await_count == env.posts_before_failure

    @pytest.mark.parametrize("pending_preparation", ["mr"], indirect=True)
    @pytest.mark.parametrize("metadata", ["missing", "wrong_version"])
    @pytest.mark.parametrize("unit_status", ["success", "failed"])
    async def test_unverified_result_keeps_pipeline(
        self,
        pending_preparation: Any,
        metadata: str,
        unit_status: str,
    ) -> None:
        env = pending_preparation
        env.client.test_jobs.return_value = [
            job("build:test", id=10, status="failed"),
            job(status=unit_status),
            job("lint"),
        ]
        if metadata == "missing":
            env.client.test_contract.side_effect = GitlabRequestRejectedError("not found", 404)
        else:
            env.client.test_contract.return_value = {"version": 1, "configuration_version": "old"}
        assert not await poll_again(env.db, env.run)
        await env.db.refresh(env.run)
        assert env.run.status == "ci_error" and remote_state(env.run)["pipeline_id"] == 42
        env.client.start_test_pipeline.assert_not_awaited()
