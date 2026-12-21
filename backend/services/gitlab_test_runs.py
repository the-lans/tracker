"""
GitLab — исполнитель общего прогона; короткий проход без ожидания runner.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any

import httpx
import sqlalchemy as sa
from pydantic import ValidationError as SchemaError
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.gitlab import (
    GitlabAccessDeniedError,
    GitlabClient,
    GitlabRateLimitError,
    GitlabRequestRejectedError,
    project_path_from_git_url,
)
from db.models.enums import TaskStatus
from db.models.repositories import GitCredential, Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from db.session import async_session_factory
from services.errors import (
    AppError,
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    ValidationError,
)
from services.git_agent import repository_path
from services.git_credentials import gitlab_api_access
from services.git_ops import _run_git
from services.gitlab_test_contract import (
    TERMINAL_JOB_STATUSES,
    CoverageOnlyResult,
    GitlabChecks,
    GitlabTestConfig,
    RemoteCheck,
    RemoteJob,
    current_jobs,
    jobs_result,
    selected_report,
)
from services.gitlab_test_detection import (
    SCRIPT_FILES,
    contract_from_documents,
    parse_documents,
)
from services.local_full_checks import (
    available_local_checks,
    freeze_local_run,
    freeze_remote_source,
    local_profile,
    missing_test_only,
)
from services.test_attempts import restart_attempt
from services.test_command_checks import CommandCheckRequest, create_command_run
from services.test_dispatch import dispatch_test
from services.test_identity import check_identity
from services.test_profile_types import TestExecutionProfile, TestProfile
from services.test_run_lock import execution_lock
from services.test_run_queries import due_gitlab_runs, identical_run
from services.test_run_results import (
    ACTIVE_RUN_STATUSES,
    FINALIZATION_TIMEOUT_SECONDS,
    ExecutionResult,
    PytestSummary,
)
from services.test_runs import create_run

logger = get_logger("gitlab_tests")
POLL_SECONDS = 15
MAX_POLL_ERRORS = 5
MAX_CANDIDATES = 20
ACTIVE = ACTIVE_RUN_STATUSES
HTTP_TIMEOUT_SECONDS = 15
MAX_HTTP_CONNECTIONS = 4
REVISION_TIMEOUT_SECONDS = 60
POLL_TIMEOUT_SECONDS = 60
MAX_ERROR_LENGTH = 3000
MAX_MISSING_JOBS_LENGTH = 2000
COVERAGE_BUDGET_SECONDS = 45
COVERAGE_REQUEST_SECONDS = 5
REPORT_BUDGET_SECONDS = 55
REPORT_REQUEST_SECONDS = 10
POST_CLOCK_SKEW_SECONDS = 2
UNKNOWN_PIPELINE_TIME = "1970-01-01T00:00:00+00:00"


@asynccontextmanager
async def test_client(
    repository: Repository, remote: RemoteCheck | None = None
) -> AsyncIterator[GitlabClient]:
    if (
        remote
        and remote.repository_url is not None
        and (
            remote.repository_url != repository.git_url
            or remote.credential_id
            != (str(repository.git_credential_id) if repository.git_credential_id else None)
        )
    ):
        raise ValidationError("Адрес или учётные данные репозитория изменились после запуска")
    async with async_session_factory() as db:
        credential = (
            await db.get(GitCredential, repository.git_credential_id)
            if repository.git_credential_id
            else None
        )
    access = gitlab_api_access(credential)
    if access is None:
        raise ValidationError(
            "Для полного прогона настройте токен GitLab API в учётных данных репозитория"
        )
    if remote and remote.api_url and remote.api_url.rstrip("/") != access.base_url.rstrip("/"):
        raise ValidationError("Адрес GitLab API изменился после запуска")
    if remote and remote.api_url is None:
        remote.api_url = access.base_url
    async with httpx.AsyncClient(
        timeout=HTTP_TIMEOUT_SECONDS, limits=httpx.Limits(max_connections=MAX_HTTP_CONNECTIONS)
    ) as http:
        yield GitlabClient(base_url=access.base_url, token=access.token, http_client=http)


async def create_gitlab_run(
    *,
    db: AsyncSession,
    task: Task,
    repository_id: uuid.UUID,
    check: str,
    source: str,
    idempotency_key: uuid.UUID,
    expected_revision: str | None = None,
) -> TestRun:
    original = await db.scalar(
        sa.select(TestRun).where(
            TestRun.task_id == task.id, TestRun.idempotency_key == idempotency_key
        )
    )
    if original is not None:
        selected_check = "unit_lint" if check in {"unit", "lint", "unit_lint"} else check
        if (
            (original.provider != "gitlab" and not (original.remote or {}).get("fallback_reason"))
            or original.repository_id != repository_id
            or original.check != selected_check
            or (
                original.provider == "gitlab"
                and expected_revision is not None
                and original.revision != expected_revision
            )
        ):
            raise ConflictError("Ключ запроса уже связан с другой проверкой")
        return original
    row = (
        await db.execute(
            sa.select(Repository, TaskRepository)
            .join(
                TaskRepository,
                TaskRepository.repository_id == Repository.id,
            )
            .where(Repository.id == repository_id, TaskRepository.task_id == task.id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Репозиторий не привязан к задаче")
    repository, binding = row
    profile = TestProfile.model_validate(repository.test_profile or {})
    config = profile.gitlab
    selected = "unit_lint" if check in {"unit", "lint", "unit_lint"} else check
    if selected not in {"unit_lint", "integration"}:
        raise ValidationError("Для полного прогона выберите unit_lint или integration")
    if profile.full_runner == "local" or (config is None and profile.full_runner == "auto"):
        snapshot = local_profile(profile, selected)
        run = await create_command_run(
            db,
            task=task,
            source=source,
            request=CommandCheckRequest(
                repository_id=repository_id,
                check=selected,
                idempotency_key=idempotency_key,
                command=snapshot.commands[selected],
                start_dependencies=profile.local_runner == "compose"
                and snapshot.start_dependencies[selected],
                services=snapshot.services if profile.local_runner == "session" else [],
                failure_exit_codes=snapshot.failure_exit_codes.get(selected),
            ),
        )
        run.remote = {
            "fallback_reason": "TEST_ONLY отключён в настройках"
            if profile.full_runner == "local"
            else "GitLab-профиль отсутствует; выбран полный локальный набор",
            "executor_switches": 0,
        }
        await db.commit()
        return run
    if config is None:
        raise ValidationError(
            "Полный прогон требует настройки GitLab; локальный запуск автоматически не выполняется"
        )
    ref = binding.branch_name
    await db.commit()  # Git, файловая система и HTTP не удерживают транзакцию БД.
    try:
        async with asyncio.timeout(REVISION_TIMEOUT_SECONDS):
            sha = await published_revision(task, repository, config, ref, expected_revision)
    except TimeoutError as exc:
        raise ExternalServiceError(
            "Истёк срок проверки опубликованной ревизии GitLab", is_transient=True
        ) from exc
    identity = check_identity(repository.id, sha, selected, config.model_dump())
    await db.execute(sa.select(Task.id).where(Task.id == task.id).with_for_update())
    existing = await db.scalar(identical_run(task.id, identity))
    if existing is not None:
        await db.commit()
        await refresh_remote_result(db, existing)
        logger.info("gitlab_test_reused", run_id=str(existing.id), status=existing.status)
        return existing
    # Общий create_run сохраняет авторизацию, проверку статуса и снимок настроек.
    run_profile = TestExecutionProfile(
        **profile.model_dump(), local_commands=dict(profile.commands)
    )
    run_profile.commands[selected] = f"GitLab TEST_PROFILE={selected}"
    run = await create_run(
        db=db,
        task=task,
        repository_id=repository_id,
        check=selected,
        source=source,
        idempotency_key=idempotency_key,
        profile_snapshot=run_profile.model_dump(),
        commit=False,
        identity=identity,
        revision=sha,
        provider="gitlab",
    )
    if run.identity != identity:
        raise ConflictError("Ключ запроса уже связан с другой ревизией")
    run.provider, run.identity, run.revision = "gitlab", identity, sha
    credential = (
        await db.get(GitCredential, repository.git_credential_id)
        if repository.git_credential_id
        else None
    )
    access = gitlab_api_access(credential)
    run.remote = RemoteCheck(
        configuration_version=config.configuration_version,
        repository_url=repository.git_url,
        credential_id=str(repository.git_credential_id) if repository.git_credential_id else None,
        api_url=access.base_url if access else None,
        project_id=config.project_id,
        ref=ref,
        sha=sha,
        profile="unit_lint" if selected == "unit_lint" else "integration",
    ).model_dump(mode="json")
    run.cleanup_status = "done"  # Локальных Docker-ресурсов у этого исполнителя нет.
    with execution_lock(run.id) as owned:
        if not owned:
            raise ConflictError("Прогон уже подготавливается другим исполнителем")
        await db.commit()
        if profile.full_runner == "auto" and available_local_checks(profile):
            try:
                revision = await freeze_remote_source(task, run)
                # Публикация SHA уже подтверждена; снимку нужна только локальная сверка.
                async with asyncio.timeout(REVISION_TIMEOUT_SECONDS):
                    await working_revision(task, repository, sha)
                run.remote = {**run.remote, "local_revision": revision}
            except (AppError, OSError, TimeoutError) as exc:
                run.remote = {
                    **run.remote,
                    "warning": f"Исходный снимок локального резерва недоступен: {str(exc)[:1000]}",
                }
            await db.commit()
    return run


async def find_pipeline(
    client: GitlabClient, remote: RemoteCheck, config: GitlabTestConfig
) -> dict[str, Any] | None:
    candidates = await client.test_pipelines(remote.project_id, ref=remote.ref, sha=remote.sha)
    # MR ref в API списка может отличаться: отдельно проверяем pipelines открытого MR.
    candidates = [
        *await client.merge_request_test_pipelines(remote.project_id, remote.ref),
        *candidates,
    ]
    seen: set[int] = set()
    for pipeline in sorted(candidates, key=lambda item: int(item["id"]), reverse=True):
        identifier = int(pipeline["id"])
        if identifier in seen or pipeline.get("sha") != remote.sha:
            continue
        seen.add(identifier)
        if len(seen) > MAX_CANDIDATES:
            raise ExternalServiceError(
                "Слишком много pipelines для ревизии; поиск ограничен", is_transient=False
            )
        variables = await client.test_pipeline_variables(remote.project_id, identifier)
        candidate = remote.model_copy(
            update={
                "contract": "test_only" if variables.get("TEST_ONLY") == "1" else "repository",
            }
        )
        names = selected_contract(config, candidate).names(candidate.profile)
        if not names:
            continue
        jobs = await client.test_jobs(remote.project_id, identifier)
        matched = await pipeline_version(
            client,
            candidate,
            identifier,
            current_jobs(jobs, names),
            variables=variables,
        )
        if matched is False:
            continue
        initializing = not jobs and pipeline.get("status") in {
            "created",
            "pending",
            "preparing",
            "running",
        }
        available = {
            job.get("name") for job in jobs if job.get("status") not in {"skipped", "manual"}
        }
        if initializing or not (set(names) - available):
            remote.contract = candidate.contract
            remote.version_pending = matched is None
            return pipeline
    return None


async def save_remote(run_id: uuid.UUID, remote: RemoteCheck, **values: Any) -> None:
    if remote._poll_started:
        remote.last_poll_duration_seconds = round(time.monotonic() - remote._poll_started, 3)
    async with async_session_factory() as db:
        await db.execute(
            sa.update(TestRun)
            .where(TestRun.id == run_id)
            .values(
                remote=remote.model_dump(mode="json"),
                heartbeat_at=datetime.now(UTC),
                **values,
            )
        )
        await db.commit()


async def finish_remote(
    run: TestRun, remote: RemoteCheck, status: str, error: str | None = None
) -> None:
    now = datetime.now(UTC)
    started = [datetime.fromisoformat(job.started_at) for job in remote.jobs if job.started_at]
    finished = [datetime.fromisoformat(job.finished_at) for job in remote.jobs if job.finished_at]
    actual_start = min(started) if started else run.started_at
    actual_finish = max(finished) if finished and status in {"passed", "failed"} else now
    remote.state = "done"
    result = ExecutionResult.model_validate(
        dict(
            attempt_started_at=actual_start or datetime.fromisoformat(remote.requested_at),
            completed_at=actual_finish,
            status=status,
            command_started=bool(remote.jobs),
            exit_code=0 if status == "passed" else None,
            error=error,
            phase="done",
            pytest_summary=PytestSummary(
                passed=sum(job.coverage_passed_count for job in remote.jobs),
                failed=0,
                errors=0,
                coverage_failed=True,
            ).model_dump()
            if any(job.coverage_failed for job in remote.jobs)
            else None,
        )
    )
    await save_remote(
        run.id,
        remote,
        status=status,
        error=error,
        finished_at=actual_finish,
        started_at=actual_start,
        exit_code=result.exit_code,
        execution_result=result.model_dump(mode="json"),
        cleanup_status="done",
        next_attempt_at=None,
    )
    logger.info(
        "gitlab_test_finished", run_id=str(run.id), status=status, pipeline_id=remote.pipeline_id
    )


async def reconcile_post(client: GitlabClient, remote: RemoteCheck) -> list[dict[str, Any]]:
    matches = []
    for item in await client.test_pipelines(remote.project_id, ref=remote.ref, sha=remote.sha):
        created = datetime.fromisoformat(item.get("created_at", UNKNOWN_PIPELINE_TIME))
        began = datetime.fromisoformat(remote.post_started_at or UNKNOWN_PIPELINE_TIME)
        if item.get("source") != "api" or created < began - timedelta(
            seconds=POST_CLOCK_SKEW_SECONDS
        ):
            continue
        variables = await client.test_pipeline_variables(remote.project_id, int(item["id"]))
        if variables == {
            "TEST_ONLY": "1",
            "TEST_PROFILE": remote.profile,
            "TEST_CONFIGURATION_VERSION": remote.configuration_version,
        }:
            matches.append(item)
    return matches


async def poll_remote(run_id: uuid.UUID) -> bool:
    """
    Один ограниченный проход. True — нужна следующая отложенная доставка.
    """
    with execution_lock(run_id) as owned:
        if not owned:
            return False
        async with async_session_factory() as db:
            row = (
                await db.execute(
                    sa.select(TestRun, Repository, Task.status)
                    .join(Repository, Repository.id == TestRun.repository_id)
                    .join(Task, Task.id == TestRun.task_id)
                    .where(TestRun.id == run_id)
                )
            ).one_or_none()
        if row is None:
            return False
        run, repository, task_status = row
        if run.provider != "gitlab" or run.status not in ACTIVE:
            return False
        if run.source != "manual" and task_status in {TaskStatus.DONE, TaskStatus.ARCHIVED}:
            run.cancel_requested = True
        if (
            run.next_attempt_at
            and run.next_attempt_at > datetime.now(UTC)
            and not run.cancel_requested
        ):
            return False
        remote = RemoteCheck.model_validate(run.remote)
        config = GitlabTestConfig.model_validate(run.profile["gitlab"])
        remote._poll_started = time.monotonic()
        remote.poll_count += 1
        try:
            async with (
                asyncio.timeout(POLL_TIMEOUT_SECONDS),
                test_client(repository, remote) as client,
            ):
                expired = datetime.now(UTC) - datetime.fromisoformat(
                    remote.requested_at
                ) > timedelta(seconds=config.timeout_seconds)
                if run.cancel_requested or expired or remote.stop_error:
                    return await stop_remote(
                        client, run, remote, timed_out=expired and not run.cancel_requested
                    )
                if not remote.pipeline_id and not await connect_pipeline(client, run, remote):
                    return False
                names = selected_contract(config, remote).names(remote.profile)
                if not names:
                    await finish_remote(
                        run,
                        remote,
                        "check_error",
                        "Интеграционные тесты не предусмотрены"
                        if remote.profile == "integration"
                        else "Набор проверок не настроен",
                    )
                    return False
                return await observe_pipeline(client, run, remote, names)
        except (
            ExternalServiceError,
            httpx.HTTPError,
            TimeoutError,
            ValidationError,
            ConflictError,
            ValueError,
            KeyError,
        ) as exc:
            remote.poll_errors += 1
            remote.api_errors += 1
            logger.warning(
                "gitlab_test_poll_failed",
                run_id=str(run.id),
                failures=remote.poll_errors,
                error_type=type(exc).__name__,
            )
            transient = isinstance(exc, (httpx.TransportError, TimeoutError)) or bool(
                getattr(exc, "is_transient", False)
            )
            if not transient or remote.poll_errors >= MAX_POLL_ERRORS:
                if missing_test_only(exc) and await fallback_local(
                    run, remote, "GitLab не создал TEST_ONLY: тестовый pipeline пуст"
                ):
                    return False
                await finish_remote(run, remote, "ci_error", str(exc)[:MAX_ERROR_LENGTH])
                return False
            await save_remote(
                run.id,
                remote,
                next_attempt_at=datetime.now(UTC)
                + timedelta(
                    seconds=max(
                        POLL_SECONDS * remote.poll_errors, getattr(exc, "retry_after_seconds", 0)
                    )
                ),
            )
            return True


async def fallback_local(run: TestRun, remote: RemoteCheck, reason: str) -> bool:
    """
    Только до запуска удалённых тестов; текущая блокировка прогона уже удерживается.
    """
    profile = TestExecutionProfile.model_validate(run.profile)
    if (
        profile.full_runner != "auto"
        or run.cancel_requested
        or remote.executor_switches
        or (remote.post_started_at and not remote.pipeline_id)
    ):
        return False
    if any(job.status not in {"skipped", "manual", "created"} for job in remote.jobs):
        return False
    try:
        snapshot = local_profile(profile, run.check)
    except ValidationError as exc:
        remote.warning = f"Локальный полный прогон недоступен: {exc}"
        return False
    async with async_session_factory() as db:
        current = await db.get(TestRun, run.id)
        task = await db.get(Task, run.task_id)
        if current is None or task is None or current.cancel_requested:
            return False
        if run.source != "manual" and task.status in {TaskStatus.DONE, TaskStatus.ARCHIVED}:
            return False
        current.remote = remote.model_dump(mode="json")
        try:
            await freeze_local_run(db, current, task, snapshot, reason[:MAX_ERROR_LENGTH])
        except (ValidationError, ConflictError, OSError, SchemaError) as exc:
            remote.warning = f"Полный локальный прогон не запущен: {str(exc)[:1000]}"
            return False
        dispatch_test(current)
    return True


async def recover_remote_runs() -> None:
    """
    Одна ограниченная пачка due-записей; HTTP здесь не выполняется.
    """

    now = datetime.now(UTC)
    async with async_session_factory() as db:
        runs = list((await db.scalars(due_gitlab_runs(now))).all())
        for run in runs:
            run.heartbeat_at = now
        await db.commit()
    for run in runs:
        dispatch_test(run)


async def retry_remote(db: AsyncSession, run: TestRun) -> TestRun:
    if run.provider != "gitlab":
        raise ValidationError("Повтор удалённой проверки доступен только для GitLab")
    if await refresh_remote_result(db, run):
        dispatch_test(run)
        return run
    previous_snapshot = RemoteCheck.model_validate(run.remote)
    observed_pipeline = None
    if previous_snapshot.pipeline_id:
        repository = await db.get(Repository, run.repository_id)
        assert repository is not None
        await db.commit()
        async with test_client(repository, previous_snapshot) as client:
            observed_pipeline = await client.test_pipeline(
                previous_snapshot.project_id, previous_snapshot.pipeline_id
            )
    locked = await db.scalar(
        sa.select(TestRun)
        .where(TestRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert locked is not None
    if locked.provider != "gitlab":
        raise ValidationError(
            "Для локального повтора запустите точечную команду текущей рабочей копии"
        )
    if locked.status in ACTIVE:
        return locked
    if observed_pipeline and observed_pipeline.get("status") not in TERMINAL_JOB_STATUSES:
        restored = RemoteCheck.model_validate(locked.remote)
        restored.poll_errors = 0
        restored.state = "queued"
        restored.requested_at = datetime.now(UTC).isoformat()
        restored.stop_started_at = None
        restored.stop_error = None
        locked.cancel_requested = False
        restored.warning = (
            "Наблюдение за существующим pipeline восстановлено; тесты не перезапускались."
        )
        locked.remote = restored.model_dump(mode="json")
        locked.status = "running"
        locked.execution_result = None
        locked.error = None
        locked.finished_at = locked.next_attempt_at = None
        await db.commit()
        dispatch_test(locked)
        return locked

    previous = RemoteCheck.model_validate(locked.remote)
    restart_attempt(locked)
    # Явный повтор создаёт новую попытку, но только после повторной сверки SHA ветки.
    previous.pipeline_id = None
    previous.jobs = []
    previous.preparation_jobs = []
    previous.report = None
    previous.owned = False
    previous.post_started_at = (
        previous_snapshot.post_started_at if previous_snapshot.pipeline_id is None else None
    )
    previous.state = "explicit_retry"
    previous.stop_started_at = None
    previous.stop_error = None
    previous.version_pending = False
    previous.poll_errors = 0
    previous.warning = None
    locked.remote = previous.model_dump(mode="json")
    previous.requested_at = datetime.now(UTC).isoformat()
    locked.remote = previous.model_dump(mode="json")
    await db.commit()
    dispatch_test(locked)
    return locked


async def supports_test_only(client: GitlabClient, remote: RemoteCheck) -> bool:
    router = await client.repository_file(remote.project_id, ".gitlab-ci.yml", remote.sha)
    contract = await client.repository_file(
        remote.project_id, ".gitlab/ci/test-only.yml", remote.sha
    )
    detected = contract_from_documents(
        parse_documents(router) if router is not None else None,
        parse_documents(contract) if contract is not None else None,
        dict.fromkeys(SCRIPT_FILES, True),
    )
    return detected is not None and detected.configuration_version == remote.configuration_version


async def connect_pipeline(client: GitlabClient, run: TestRun, remote: RemoteCheck) -> bool:
    pipeline: dict[str, Any] | None = None
    if remote.post_started_at:
        matches = await reconcile_post(client, remote)
        if len(matches) != 1:
            await finish_remote(
                run,
                remote,
                "ci_error",
                ("Результат создания pipeline не определён; автоматический повтор POST запрещён"),
            )
            return False
        pipeline = matches[0]
        remote.owned = False
        remote.contract = "test_only"
        remote.warning = "Pipeline найден после неопределённого POST; владение не подтверждено."
    elif remote.state != "explicit_retry":
        pipeline = await find_pipeline(
            client, remote, GitlabTestConfig.model_validate(run.profile["gitlab"])
        )
    if pipeline is None:
        if not await supports_test_only(client, remote):
            reason = "Поддержка TEST_ONLY этой ревизией не подтверждена; обычный CI не запускался"
            if await fallback_local(run, remote, reason):
                return False
            await finish_remote(run, remote, "check_error", reason)
            return False
        branch = await client.branch(remote.project_id, remote.ref)
        if branch.get("commit", {}).get("id") != remote.sha:
            raise ConflictError("Ветка сдвинулась; запустите проверку нового коммита")
        async with async_session_factory() as db:
            current = await db.get(TestRun, run.id)
            if current is None or current.cancel_requested:
                await finish_remote(run, remote, "cancelled", "Проверка остановлена пользователем")
                return False
        remote.post_started_at = datetime.now(UTC).isoformat()
        await save_remote(run.id, remote)
        try:
            pipeline = await client.start_test_pipeline(
                remote.project_id, remote.ref, remote.profile, remote.configuration_version
            )
        except (GitlabAccessDeniedError, GitlabRateLimitError, GitlabRequestRejectedError):
            # Сервер определённо отклонил запрос: неопределённого POST здесь нет.
            remote.post_started_at = None
            await save_remote(run.id, remote)
            raise
        remote.owned = True
        remote.contract = "test_only"
        remote.version_pending = False
    remote.pipeline_id = int(pipeline["id"])
    remote.web_url = str(pipeline.get("web_url", ""))
    await save_remote(run.id, remote)
    if pipeline.get("sha") != remote.sha or (
        remote.owned and (pipeline.get("ref") != remote.ref or pipeline.get("source") != "api")
    ):
        if remote.owned:
            remote.stop_error = "Pipeline проверяет другую ревизию; результат не принят"
            await save_remote(run.id, remote)
            return await stop_remote(client, run, remote, timed_out=False)
        await finish_remote(
            run,
            remote,
            "ci_error",
            "Pipeline проверяет другую ревизию; результат не принят",
        )
        return False
    return True


async def observe_pipeline(
    client: GitlabClient, run: TestRun, remote: RemoteCheck, names: list[str]
) -> bool:
    assert remote.pipeline_id is not None
    pipeline = await client.test_pipeline(remote.project_id, remote.pipeline_id)
    if pipeline.get("sha") != remote.sha:
        raise ValidationError("SHA подключённого pipeline изменился")
    jobs = await client.test_jobs(remote.project_id, remote.pipeline_id)
    remote.jobs = current_jobs(jobs, names)
    config = GitlabTestConfig.model_validate(run.profile["gitlab"])
    contract = selected_contract(config, remote)
    remote.preparation_jobs = current_jobs(jobs, contract.preparation)
    remote.last_success_at = datetime.now(UTC).isoformat()
    remote.poll_errors = 0
    remote.state = (
        "running"
        if any(job.status == "running" for job in remote.jobs)
        else "preparing"
        if pipeline.get("status") == "running"
        else "queued"
    )
    preparation_failed = any(job.status == "failed" for job in remote.preparation_jobs)
    if preparation_failed and jobs_result(remote.jobs, names) not in {"passed", "failed"}:
        return await resolve_preparation_failure(run, remote)
    if (
        not preparation_failed
        and not remote.owned
        and any(job.status in {"manual", "skipped"} for job in remote.jobs)
    ):
        return await select_test_only(run, remote)
    if remote.version_pending:
        matched = await pipeline_version(client, remote, remote.pipeline_id, remote.jobs)
        if matched is False:
            return await select_test_only(run, remote)
        if matched is None:
            if pipeline.get("status") in TERMINAL_JOB_STATUSES:
                return await select_test_only(run, remote)
            await save_observation(run, remote)
            return True
        remote.version_pending = False
    if not (set(names) - {job.name for job in remote.jobs}) and all(
        job.status in TERMINAL_JOB_STATUSES for job in remote.jobs
    ):
        await apply_coverage_results(client, run, remote)
    effective_jobs = [
        job.model_copy(update={"status": "success"}) if job.coverage_failed else job
        for job in remote.jobs
    ]
    result = jobs_result(effective_jobs, names)
    if (
        remote.owned
        and pipeline.get("status") in {"success", "failed", "skipped"}
        and not preparation_failed
        and (set(names) - {job.name for job in remote.jobs})
        and await fallback_local(run, remote, "В TEST_ONLY pipeline отсутствует нужный набор jobs")
    ):
        return False
    if result in {"check_error", "cancelled"} and preparation_failed:
        result = "ci_error"
    if (
        result == "check_error"
        and not remote.owned
        and pipeline.get("status") in TERMINAL_JOB_STATUSES
        and (set(names) - {job.name for job in remote.jobs})
    ):
        return await select_test_only(run, remote)
    # На ранней стадии pipeline jobs ещё могут появиться.
    if result == "check_error" and pipeline.get("status") not in TERMINAL_JOB_STATUSES:
        result = None
    if result is not None:
        await collect_selected_report(client, run, remote)
        if remote.report and (remote.report["failed_count"] or remote.report["error_count"]):
            result = "failed"
        elif remote.report and remote.report["success_count"] == 0:
            result = "check_error"
        await finish_remote(run, remote, result, result_error(remote, names, result))
        return False
    await save_observation(run, remote)
    return True


async def save_observation(run: TestRun, remote: RemoteCheck) -> None:
    started = [job.started_at for job in remote.jobs if job.started_at]
    await save_remote(
        run.id,
        remote,
        status="running" if started else remote.state,
        started_at=datetime.fromisoformat(min(started)) if started else None,
        next_attempt_at=datetime.now(UTC) + timedelta(seconds=POLL_SECONDS),
    )


async def resolve_preparation_failure(run: TestRun, remote: RemoteCheck) -> bool:
    if any(job.status == "running" for job in remote.jobs):
        await save_observation(run, remote)
        return True
    await finish_remote(
        run,
        remote,
        "ci_error",
        "Подготовка GitLab завершилась с ошибкой; обязательные проверки не подтверждены",
    )
    return False


async def select_test_only(run: TestRun, remote: RemoteCheck) -> bool:
    if any(job.status == "failed" for job in remote.preparation_jobs):
        return await resolve_preparation_failure(run, remote)
    remote.pipeline_id = None
    remote.post_started_at = None
    remote.owned = False
    remote.web_url = ""
    remote.state = "explicit_retry"
    remote.version_pending = False
    remote.jobs = []
    remote.preparation_jobs = []
    remote.report = None
    await save_remote(
        run.id,
        remote,
        status="queued",
        started_at=None,
        next_attempt_at=datetime.now(UTC),
    )
    return True


async def stop_remote(
    client: GitlabClient, run: TestRun, remote: RemoteCheck, *, timed_out: bool
) -> bool:
    if not remote.pipeline_id and remote.post_started_at:
        candidates = await reconcile_post(client, remote)
        if len(candidates) != 1:
            remote.warning = (
                "Создание pipeline не подтверждено; проверить и отменить "
                "удалённую работу автоматически не удалось."
            )
            await finish_remote(run, remote, "ci_error", remote.warning)
            return False
        remote.pipeline_id = int(candidates[0]["id"])
        remote.owned = False
    if remote.pipeline_id and remote.owned:
        if remote.stop_started_at is None:
            remote.stop_started_at = datetime.now(UTC).isoformat()
        if remote.state != "cancelling":
            await client.cancel_test_pipeline(remote.project_id, remote.pipeline_id)
            remote.state = "cancelling"
            await save_remote(run.id, remote)
        pipeline = await client.test_pipeline(remote.project_id, remote.pipeline_id)
        if pipeline.get("status") not in TERMINAL_JOB_STATUSES:
            deadline = run.profile.get("finalization_timeout_seconds", FINALIZATION_TIMEOUT_SECONDS)
            if datetime.now(UTC) - datetime.fromisoformat(remote.stop_started_at) > timedelta(
                seconds=deadline
            ):
                remote.warning = (
                    "Отмена GitLab не подтверждена; удалённый pipeline может продолжать работу."
                )
                await finish_remote(run, remote, "ci_error", remote.warning)
                return False
            await save_remote(
                run.id, remote, next_attempt_at=datetime.now(UTC) + timedelta(seconds=POLL_SECONDS)
            )
            return True
    elif remote.pipeline_id:
        remote.warning = (
            "Наблюдение остановлено. Общий pipeline MR продолжает выполняться в GitLab."
        )
    await finish_remote(
        run,
        remote,
        "ci_error" if remote.stop_error else "timed_out" if timed_out else "cancelled",
        remote.stop_error or ("Истёк срок ожидания GitLab" if timed_out else None),
    )
    return False


async def apply_coverage_results(client: GitlabClient, run: TestRun, remote: RemoteCheck) -> None:
    assert remote.pipeline_id is not None
    config = GitlabTestConfig.model_validate(run.profile["gitlab"])
    contract = selected_contract(config, remote)
    if any(job.name in contract.lint and job.status == "failed" for job in remote.jobs):
        return
    for job in remote.jobs:
        if (
            job.status not in {"success", "failed"}
            or (job.name in contract.lint and job.status != "success")
            or job.failure_reason not in {None, "script_failure"}
        ):
            continue
        remaining = remaining_poll_budget(
            remote,
            budget=COVERAGE_BUDGET_SECONDS,
            request=COVERAGE_REQUEST_SECONDS,
        )
        if remaining <= 0:
            break
        try:
            async with asyncio.timeout(min(COVERAGE_REQUEST_SECONDS, remaining)):
                result = CoverageOnlyResult.model_validate(
                    await client.coverage_only_result(remote.project_id, job.id)
                )
        except (ExternalServiceError, SchemaError, ValueError, TimeoutError):
            continue
        job.coverage_failed = True
        job.coverage_passed_count = result.passed


async def working_revision(
    task: Task, repository: Repository, expected_revision: str | None = None
) -> str:
    path = await asyncio.to_thread(repository_path, task, repository)
    _, dirty, _ = await _run_git(
        "status", "--porcelain", "--untracked-files=normal", cwd=path, env=dict(os.environ)
    )
    if dirty.strip():
        raise ConflictError("Сначала закоммитьте и опубликуйте изменения в ветку задачи")
    _, head, _ = await _run_git("rev-parse", "HEAD", cwd=path, env=dict(os.environ))
    sha = head.strip()
    if expected_revision is not None and sha != expected_revision:
        raise ConflictError("Ревизия изменилась между запуском двух профилей")
    return sha


async def published_revision(
    task: Task,
    repository: Repository,
    config: GitlabTestConfig,
    ref: str,
    expected_revision: str | None,
) -> str:
    sha = await working_revision(task, repository, expected_revision)
    async with test_client(repository) as client:
        project = await client.get_project(project_path_from_git_url(repository.git_url))
        if project.get("id") != config.project_id:
            raise ValidationError("Project ID GitLab не соответствует Git URL репозитория")
        branch = await client.branch(config.project_id, ref)
    if branch.get("commit", {}).get("id") != sha:
        raise ConflictError("Ветка GitLab не содержит текущий HEAD; сначала выполните push")
    if branch.get("protected"):
        raise ValidationError("TEST_ONLY поддерживает только незащищённые ветки задач")
    return sha


def result_error(remote: RemoteCheck, names: list[str], status: str) -> str | None:
    if status == "passed":
        return None
    missing = set(names) - {job.name for job in remote.jobs}
    if missing:
        return (
            "В pipeline отсутствуют обязательные jobs: "
            + ", ".join(sorted(missing))[:MAX_MISSING_JOBS_LENGTH]
        )
    failures = [
        f"{job.name}: {job.failure_reason or job.status}"
        for job in [*remote.preparation_jobs, *remote.jobs]
        if job.status in {"failed", "skipped", "canceled"}
    ]
    return ("Проверки GitLab не завершились успешно. " + "; ".join(failures))[:MAX_ERROR_LENGTH]


async def collect_selected_report(client: GitlabClient, run: TestRun, remote: RemoteCheck) -> None:
    remote.report = None
    assert remote.pipeline_id is not None
    remaining = remaining_poll_budget(
        remote,
        budget=REPORT_BUDGET_SECONDS,
        request=REPORT_REQUEST_SECONDS,
    )
    if remaining <= 0:
        remote.warning = "Отчёт не загружен в бюджет времени; результат подтверждён статусами jobs."
        return
    try:
        async with asyncio.timeout(min(REPORT_REQUEST_SECONDS, remaining)):
            summary = await client.test_report_summary(remote.project_id, remote.pipeline_id)
            remote.report = selected_report(summary, remote.jobs)
            if remote.report and (remote.report["failed_count"] or remote.report["error_count"]):
                remote.report = selected_report(
                    summary,
                    remote.jobs,
                    await client.test_report(remote.project_id, remote.pipeline_id),
                    environment=client.log_environment(run.profile.get("environment", {})),
                )
    except (ExternalServiceError, TimeoutError, ValueError, TypeError):
        remote.warning = "Отчёт недоступен; результат подтверждён статусами jobs."


async def refresh_remote_result(db: AsyncSession, run: TestRun) -> bool:
    """
    Внешний retry меняет job ID; обновляем существующий прогон вместо нового POST.
    """

    if run.status in ACTIVE:
        return False
    remote = RemoteCheck.model_validate(run.remote or {})
    if not remote.pipeline_id or remote.stop_error or not remote.jobs:
        return False
    repository = await db.get(Repository, run.repository_id)
    if repository is None:
        raise NotFoundError("Репозиторий не найден")
    config = GitlabTestConfig.model_validate(run.profile["gitlab"])
    names = selected_contract(config, remote).names(remote.profile)
    previous_jobs = job_signature(remote.jobs)
    previous_status = run.status
    previous_attempts = len(run.attempts or [])
    previous_cancel = run.cancel_requested
    await db.commit()
    async with test_client(repository, remote) as client:
        pipeline = await client.test_pipeline(remote.project_id, remote.pipeline_id)
        if pipeline.get("sha") != remote.sha:
            raise ValidationError("SHA подключённого pipeline изменился")
        observed = current_jobs(
            await client.test_jobs(remote.project_id, remote.pipeline_id), names
        )
    locked = await db.scalar(
        sa.select(TestRun)
        .where(TestRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert locked is not None
    if locked.status in ACTIVE or (locked.remote or {}).get("pipeline_id") != remote.pipeline_id:
        await db.commit()
        return locked.status in ACTIVE
    current = RemoteCheck.model_validate(locked.remote or {})
    # Ответ API относится к исходному снимку, а не к более новой попытке в БД.
    if (
        job_signature(observed) == previous_jobs
        or job_signature(current.jobs) != previous_jobs
        or locked.status != previous_status
        or len(locked.attempts or []) != previous_attempts
        or locked.cancel_requested != previous_cancel
    ):
        await db.commit()
        return False
    restart_attempt(locked)
    remote = current
    remote.jobs = observed
    remote.preparation_jobs = []
    remote.report = None
    remote.warning = None
    remote.requested_at = datetime.now(UTC).isoformat()
    remote.state = "refreshing"
    remote.stop_started_at = None
    remote.poll_errors = 0
    locked.remote = remote.model_dump(mode="json")
    await db.commit()
    return True


async def pipeline_version(
    client: GitlabClient,
    remote: RemoteCheck,
    pipeline_id: int,
    jobs: list[RemoteJob],
    *,
    variables: dict[str, str] | None = None,
) -> bool | None:
    """
    None: MR ещё выполняется и пока не опубликовал подтверждение версии.
    """
    if variables is None:
        variables = await client.test_pipeline_variables(remote.project_id, pipeline_id)
    version = variables.get("TEST_CONFIGURATION_VERSION")
    if version:
        return version == remote.configuration_version and (
            variables.get("TEST_ONLY") != "1" or variables.get("TEST_PROFILE") == remote.profile
        )
    if not jobs or any(job.status not in TERMINAL_JOB_STATUSES for job in jobs):
        return None
    for job in jobs:
        try:
            contract = await client.test_contract(remote.project_id, job.id)
        except GitlabRequestRejectedError as exc:
            if exc.status_code == HTTPStatus.NOT_FOUND:
                return False
            raise
        if (
            not isinstance(contract, dict)
            or contract.get("version") != 1
            or contract.get("configuration_version") != remote.configuration_version
        ):
            return False
    return True


def selected_contract(config: GitlabTestConfig, remote: RemoteCheck) -> GitlabChecks:
    return config.test_only_jobs if remote.contract == "test_only" else config.jobs


def remaining_poll_budget(remote: RemoteCheck, *, budget: int, request: int) -> float:
    return budget - (time.monotonic() - remote._poll_started) if remote._poll_started else request


def job_signature(jobs: list[RemoteJob]) -> list[tuple[int, str]]:
    return sorted((job.id, job.status) for job in jobs)
