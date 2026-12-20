"""
Отдельная очередь исполнения проверок и восстановления их ресурсов.
"""

import uuid
from datetime import UTC, datetime

from db.models.test_runs import TestRun
from db.session import async_session_factory
from services import test_admission
from services.test_agent import execute_ci_agent
from services.test_executor_fallback import fallback_to_gitlab
from services.test_runs import (
    CI_RETRY_MIN_SECONDS,
    cleanup_run,
    defer_for_predecessor,
    docker_command,
    execute_run,
)
from tasks.async_runner import run_with_fresh_pool
from tasks.celery_app import celery_app


@celery_app.task(name="execute_test_run")
def execute_test_run(run_id: str) -> None:
    run_with_fresh_pool(_execute(uuid.UUID(run_id)))


async def _execute(run_id: uuid.UUID) -> None:
    async with async_session_factory() as db:
        run = await db.get(TestRun, run_id)
    if run is not None and (run.remote or {}).get("fallback_pending"):
        await fallback_to_gitlab(run_id)
        return
    if run is not None and run.provider == "gitlab":
        await _observe_gitlab(run_id)
        return
    if (
        run is not None
        and run.status == "queued"
        and run.termination_reason == "resource_wait"
        and run.cleanup_status != "done"
    ):
        cleanup_test_run.apply_async(
            args=[str(run_id)], countdown=test_admission.RESOURCE_RETRY_SECONDS
        )
        return
    if (
        run is not None
        and run.cleanup_status in {"failed", "running"}
        and (not run.execution_result or run.execution_result.get("phase") == "done")
    ):
        return  # Незавершённый результат восстанавливаем, новую команду не запускаем.
    predecessor = (
        await test_admission.queue_predecessor(run, docker_command) if run is not None else None
    )
    if predecessor and run is not None:
        if await defer_for_predecessor(run_id, predecessor):
            execute_test_run.apply_async(
                args=[str(run_id)], countdown=test_admission.RESOURCE_RETRY_SECONDS
            )
        return
    if (
        run is not None
        and run.source == "ci-agent"
        and not run.execution_result
        and not run.profile.get("infrastructure_attempts")
        and not run.profile.get(test_admission.EXECUTION_REQUESTED_KEY)
    ):
        deferred = await execute_ci_agent(run_id)
        if not deferred:
            await fallback_to_gitlab(run_id)
            return
    else:
        await execute_run(run_id)
    if await fallback_to_gitlab(run_id):
        return
    # Единственный владелец повторной постановки после выхода вложенного SDK.
    async with async_session_factory() as db:
        current = await db.get(TestRun, run_id)
        if current is not None and (
            current.status in {"awaiting_limit", "queued"}
            or (current.status == "retrying" and (current.resource_usage or {}).get("wait_reason"))
        ):
            if current.termination_reason == "resource_wait" and current.cleanup_status != "done":
                cleanup_test_run.apply_async(
                    args=[str(run_id)], countdown=test_admission.RESOURCE_RETRY_SECONDS
                )
                return
            if current.cleanup_status == "failed":
                return
            delay = (
                max(
                    (current.next_attempt_at - datetime.now(UTC)).total_seconds(),
                    CI_RETRY_MIN_SECONDS,
                )
                if current.next_attempt_at
                else test_admission.RESOURCE_RETRY_SECONDS
            )
            execute_test_run.apply_async(args=[str(run_id)], countdown=delay)


@celery_app.task(
    name="cleanup_test_run",
    autoretry_for=(RuntimeError, OSError, TimeoutError),
    retry_backoff=True,
    max_retries=5,
)
def cleanup_test_run(run_id: str) -> None:
    run_with_fresh_pool(_cleanup_and_resume(uuid.UUID(run_id)))


async def _cleanup_and_resume(run_id: uuid.UUID) -> None:
    await cleanup_run(run_id)
    async with async_session_factory() as db:
        run = await db.get(TestRun, run_id)
    if run is None:
        return
    if run.cleanup_status != "done":
        raise RuntimeError("Очистка прогона ещё не подтверждена")
    if await fallback_to_gitlab(run_id):
        return
    if run.status == "queued":
        execute_test_run.delay(str(run_id))


@celery_app.task(name="observe_gitlab_test")
def observe_gitlab_test(run_id: str) -> None:
    run_with_fresh_pool(_observe_gitlab(uuid.UUID(run_id)))


async def _observe_gitlab(run_id: uuid.UUID) -> None:
    from services.gitlab_test_runs import POLL_SECONDS, poll_remote

    if await poll_remote(run_id):
        async with async_session_factory() as db:
            current = await db.get(TestRun, run_id)
        delay = (
            max((current.next_attempt_at - datetime.now(UTC)).total_seconds(), 1)
            if current and current.next_attempt_at
            else POLL_SECONDS
        )
        observe_gitlab_test.apply_async(args=[str(run_id)], countdown=delay)
