"""
Локально → TEST_ONLY: отсутствие инструмента, один переход, тот же код.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
import uuid
from pathlib import Path
from typing import Literal

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import TaskStatus
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from db.session import async_session_factory
from services import gitlab_test_runs
from services.errors import AppError
from services.git_agent import repository_path
from services.gitlab_test_contract import GitlabTestConfig, RemoteCheck
from services.test_attempts import restart_attempt
from services.test_check_snapshot import freeze_snapshot
from services.test_dispatch import dispatch_test
from services.test_profile_types import TestExecutionProfile
from services.test_run_lock import execution_lock

MAX_PREFLIGHT_ATTEMPTS = 3
PREFLIGHT_RETRY_SECONDS = 1
PREFLIGHT_TIMEOUT_SECONDS = 60
MAX_FALLBACK_ERROR_LENGTH = 1000
MISSING_TOOL_EXIT_CODE = 127
LAUNCHER_MISSING_EXIT_CODES = frozenset({1, 2})
TEST_FAILURE_PATTERN = re.compile(
    r"--- FAIL:|AssertionError|(?:^|\n)FAILED \S|Tests:\s*\d+ failed",
)
FULL_CHECK_EXIT_PATTERN = re.compile(r"TRACKER_FULL_EXIT unit=(\d+) lint=(\d+)")
MISSING_LAUNCHER_PATTERN = re.compile(
    r"(?:python[^\n]*: No module named (?:pytest|coverage)\b"
    r"|cgo: C compiler [^\n]* not found)",
)
MISSING_SHELL_MARKERS = ("command not found", ": not found")


def missing_local_tool(run: TestRun) -> bool:
    result = run.execution_result or {}
    summary = result.get("pytest_summary") or {}
    text = (run.logs or "") + "\n" + (run.error or "")
    if TEST_FAILURE_PATTERN.search(text):
        return False
    combined = FULL_CHECK_EXIT_PATTERN.findall(text)
    if combined:
        codes = [int(code) for code in combined[-1]]
        if run.exit_code == MISSING_TOOL_EXIT_CODE and any(
            code not in {0, MISSING_TOOL_EXIT_CODE} for code in codes
        ):
            return False
        if run.exit_code != MISSING_TOOL_EXIT_CODE and sum(code != 0 for code in codes) > 1:
            return False
    shell_missing = run.exit_code == MISSING_TOOL_EXIT_CODE and any(
        marker in text.lower() for marker in MISSING_SHELL_MARKERS
    )
    launcher_missing = run.exit_code in LAUNCHER_MISSING_EXIT_CODES and bool(
        MISSING_LAUNCHER_PATTERN.search(text),
    )
    return bool(
        (
            run.status in {"ci_error", "check_error", "failed"}
            or (run.status == "retrying" and (run.remote or {}).get("fallback_pending"))
        )
        and (shell_missing or launcher_missing)
        and not any(summary.get(name) for name in ("failed", "errors", "coverage_failed"))
    )


def reverse_target(run: TestRun) -> Literal["unit_lint", "integration"] | None:
    if run.provider != "tracker" or run.cancel_requested or run.cleanup_status != "done":
        return None
    if not missing_local_tool(run):
        return None
    profile = TestExecutionProfile.model_validate(run.profile)
    metadata = run.remote or {}
    selected = (profile.command_request or {}).get("gitlab_profile")
    if not selected and run.check in {"unit_lint", "integration"}:
        selected = run.check
    if (
        profile.full_runner != "auto"
        or not profile.gitlab
        or not run.revision
        or metadata.get("executor_switches", 0)
        or metadata.get("fallback_blocked")
        or (
            metadata.get("fallback_preflight_attempts", 0) >= MAX_PREFLIGHT_ATTEMPTS
            and not metadata.get("fallback_pending")
        )
        or selected not in {"unit_lint", "integration"}
        or not profile.gitlab.test_only_jobs.names(selected)
    ):
        return None
    return "unit_lint" if selected == "unit_lint" else "integration"


async def _verify_local_revision(task: Task, repository: Repository, revision: str | None) -> None:
    with tempfile.TemporaryDirectory(prefix="tracker-fallback-") as temp:
        copying = asyncio.create_task(
            asyncio.to_thread(
                freeze_snapshot,
                repository_path(task, repository),
                Path(temp) / "source",
            ),
        )
        try:
            current_revision = await asyncio.shield(copying)
        except asyncio.CancelledError:
            await copying
            raise
        if current_revision != revision:
            raise ValueError("Рабочая копия изменилась после локальной проверки")


async def _published_revision_with_retry(
    *,
    db: AsyncSession,
    run: TestRun,
    task: Task,
    repository: Repository,
    config: GitlabTestConfig,
    ref: str,
) -> str | None:
    metadata = run.remote or {}
    async with asyncio.timeout(PREFLIGHT_TIMEOUT_SECONDS):
        for attempt in range(
            metadata.get("fallback_preflight_attempts", 0) + 1,
            MAX_PREFLIGHT_ATTEMPTS + 1,
        ):
            metadata = {**metadata, "fallback_preflight_attempts": attempt}
            await db.refresh(run)
            if run.cancel_requested:
                return None
            run.remote = {**metadata, "fallback_pending": True}
            await db.commit()
            try:
                return await gitlab_test_runs.published_revision(
                    task, repository, config, ref, None
                )
            except (AppError, httpx.TransportError, TimeoutError) as exc:
                transient = isinstance(exc, (httpx.TransportError, TimeoutError)) or bool(
                    getattr(exc, "is_transient", False),
                )
                if not transient or attempt >= MAX_PREFLIGHT_ATTEMPTS:
                    raise
                await asyncio.sleep(PREFLIGHT_RETRY_SECONDS * attempt)
    return None


async def fallback_to_gitlab(run_id: uuid.UUID) -> bool:
    with execution_lock(run_id) as owned:
        if not owned:
            return False
        async with async_session_factory() as db:
            run = await db.get(TestRun, run_id)
            metadata = (run.remote or {}) if run is not None else {}
            if run is not None and metadata.get("fallback_pending") and run.cancel_requested:
                run.status = metadata.get("fallback_original_status", "check_error")
                run.remote = {**metadata, "fallback_pending": False}
                await db.commit()
                return False
            if run is None or (selected := reverse_target(run)) is None:
                return False
            profile = TestExecutionProfile.model_validate(run.profile)
            assert profile.gitlab is not None
            metadata = run.remote or {}
            original_status = metadata.get("fallback_original_status", run.status)
            if metadata.get("fallback_preflight_attempts", 0) >= MAX_PREFLIGHT_ATTEMPTS:
                run.status = original_status
                run.remote = {
                    **metadata,
                    "fallback_pending": False,
                    "fallback_blocked": True,
                    "fallback_warning": (
                        "Попытки переключения исчерпаны. Проверьте настройки и нажмите «Повторить»."
                    ),
                }
                await db.commit()
                return False
            row = (
                await db.execute(
                    sa.select(Repository, TaskRepository)
                    .join(TaskRepository, TaskRepository.repository_id == Repository.id)
                    .where(
                        Repository.id == run.repository_id, TaskRepository.task_id == run.task_id
                    )
                )
            ).one_or_none()
            task = await db.get(Task, run.task_id, with_for_update=True)
            if (
                row is None
                or task is None
                or (
                    run.source != "manual" and task.status in {TaskStatus.DONE, TaskStatus.ARCHIVED}
                )
            ):
                if metadata.get("fallback_pending"):
                    run.status = original_status
                    run.remote = {**metadata, "fallback_pending": False, "fallback_blocked": True}
                    await db.commit()
                return False
            repository, binding = row
            initial_task_status = task.status
            metadata = {**metadata, "fallback_original_status": original_status}
            run.status = "retrying"
            run.remote = {**metadata, "fallback_pending": True}
            await db.commit()
            try:
                await _verify_local_revision(task, repository, run.revision)
                sha = await _published_revision_with_retry(
                    db=db,
                    run=run,
                    task=task,
                    repository=repository,
                    config=profile.gitlab,
                    ref=binding.branch_name,
                )
                metadata = run.remote or {}
                if sha is None:
                    run.status = original_status
                    run.remote = {**metadata, "fallback_pending": False}
                    await db.commit()
                    return False
            except (AppError, ValueError, OSError, TimeoutError, httpx.TransportError) as exc:
                metadata = run.remote or {}
                run.status = original_status
                run.remote = {
                    **metadata,
                    "fallback_pending": False,
                    "fallback_blocked": True,
                    "fallback_warning": (
                        "Переключение в GitLab не выполнено: "
                        f"{str(exc)[:MAX_FALLBACK_ERROR_LENGTH]}. "
                        "Проверьте доступы и настройки репозитория и нажмите «Повторить»."
                    ),
                }
                await db.commit()
                return False
            reason = (
                "Локальный набор не удалось выполнить: отсутствует инструмент "
                f"(код {run.exit_code}). "
                f"Переключено в GitLab TEST_ONLY: {selected}. "
                + (
                    "Повторяется полный набор."
                    if run.check == selected
                    else "Вместо точечной команды выполняется полный набор."
                )
            )
            original_check, local_revision = run.check, run.revision
            await db.refresh(task, with_for_update=True)
            await db.refresh(run, with_for_update=True)
            if (
                run.cancel_requested
                or run.provider != "tracker"
                or not missing_local_tool(run)
                or (task.status != initial_task_status and task.status == TaskStatus.PAUSED)
                or (
                    run.source != "manual" and task.status in {TaskStatus.DONE, TaskStatus.ARCHIVED}
                )
            ):
                run.status = original_status
                run.remote = {**metadata, "fallback_pending": False}
                await db.commit()
                return False
            run.status = original_status
            restart_attempt(run)
            run.provider = "gitlab"
            run.check = selected
            run.identity = None
            run.revision = sha
            run.remote = RemoteCheck(
                configuration_version=profile.gitlab.configuration_version,
                repository_url=repository.git_url,
                credential_id=str(repository.git_credential_id)
                if repository.git_credential_id
                else None,
                project_id=profile.gitlab.project_id,
                ref=binding.branch_name,
                sha=sha,
                profile=selected,
                contract="test_only",
                state="explicit_retry",
                fallback_reason=reason,
                executor_switches=1,
                original_check=original_check,
                local_revision=local_revision,
            ).model_dump(mode="json")
            profile.local_commands = dict(profile.commands)
            profile.commands[selected] = f"GitLab TEST_PROFILE={selected}"
            run.profile = profile.model_dump()
            await db.commit()
            dispatch_test(run)
            return True
