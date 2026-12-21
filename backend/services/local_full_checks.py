"""
Полные локальные наборы; точечные команды не меняют исполнителя.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
from http import HTTPStatus
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from clients.gitlab import GitlabRequestRejectedError
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services.errors import ConflictError, ValidationError
from services.session_container import DEFAULT_SESSION_IMAGE, SESSION_IMAGE_ENV
from services.session_test_environment import connection_environment
from services.task_workspace import task_repos_path
from services.test_attempts import MAX_SAVED_ATTEMPTS, restart_attempt
from services.test_check_snapshot import freeze_snapshot
from services.test_command_checks import CommandCheckRequest
from services.test_profile_types import MAX_FAILURE_EXIT_CODE, TestExecutionProfile, TestProfile
from services.test_runs import run_directory

INFRASTRUCTURE_EXIT_CODE = MAX_FAILURE_EXIT_CODE + 1
DEFAULT_FAILURE_EXIT_CODE = 1
REVISION_DISPLAY_LENGTH = 12
EMPTY_PIPELINE_MARKERS = (
    "resulting pipeline would have been empty",
    "no stages / jobs for this pipeline",
    "no stages/jobs for this pipeline",
    "pipeline filtered out by workflow rules",
    "missing ci config file",
)


def full_command(profile: TestProfile, check: str) -> str:
    if check == "unit_lint" and not profile.commands.get(check):
        if not profile.commands.get("unit") or not profile.commands.get("lint"):
            raise ValidationError("Для полного локального прогона настройте команды unit и lint")
        return (
            "tracker_unit_exit=0\n"
            f"sh -c {shlex.quote(profile.commands['unit'])} || tracker_unit_exit=$?\n"
            "tracker_lint_exit=0\n"
            f"sh -c {shlex.quote(profile.commands['lint'])} || tracker_lint_exit=$?\n"
            "printf '\\nTRACKER_FULL_EXIT unit=%s lint=%s\\n' "
            '"$tracker_unit_exit" "$tracker_lint_exit"\n'
            f'if [ "$tracker_unit_exit" -ge {INFRASTRUCTURE_EXIT_CODE} ]; then '
            'exit "$tracker_unit_exit"; fi\n'
            f'if [ "$tracker_lint_exit" -ge {INFRASTRUCTURE_EXIT_CODE} ]; then '
            'exit "$tracker_lint_exit"; fi\n'
            'if [ "$tracker_unit_exit" -ne 0 ]; then exit "$tracker_unit_exit"; fi\n'
            'exit "$tracker_lint_exit"'
        )
    command = profile.commands.get(check)
    if not command:
        raise ValidationError(f"Не настроена команда полного локального набора {check}")
    return command


def local_profile(profile: TestProfile, check: str) -> TestExecutionProfile:
    snapshot = TestExecutionProfile.model_validate(profile.model_dump())
    if snapshot.local_commands is not None:
        snapshot.commands = dict(snapshot.local_commands)
    snapshot.commands[check] = full_command(snapshot, check)
    if check == "unit_lint" and check not in profile.failure_exit_codes:
        snapshot.failure_exit_codes[check] = sorted(
            set(
                profile.failure_exit_codes.get("unit", [DEFAULT_FAILURE_EXIT_CODE])
                + profile.failure_exit_codes.get("lint", [DEFAULT_FAILURE_EXIT_CODE])
            )
        )
    snapshot.start_dependencies[check] = profile.local_runner == "compose" and any(
        profile.start_dependencies.get(name, name != "lint")
        for name in (("unit", "lint") if check == "unit_lint" else (check,))
    )
    if profile.local_runner == "session":
        snapshot.runner_image = os.environ.get(SESSION_IMAGE_ENV, DEFAULT_SESSION_IMAGE)
        snapshot.start_dependencies[check] = bool(snapshot.services)
        snapshot.environment = {**snapshot.environment, **connection_environment(snapshot.services)}
    return snapshot


def available_local_checks(profile: TestProfile) -> list[str]:
    result: list[str] = []
    for check in ("unit_lint", "integration"):
        try:
            full_command(profile, check)
        except ValidationError:
            continue
        result.append(check)
    return result


async def freeze_local_run(
    db: AsyncSession, run: TestRun, task: Task, snapshot: TestExecutionProfile, reason: str
) -> None:
    """
    Вызывается под блокировкой прогона; удалённые тесты ещё не запускались.
    """
    if run.cleanup_status != "done" or len(run.attempts or []) >= MAX_SAVED_ATTEMPTS:
        raise ConflictError(
            "Локальный резерв недоступен: очистка не закончена или исчерпаны попытки"
        )
    snapshot.command_request = CommandCheckRequest(
        repository_id=run.repository_id,
        idempotency_key=run.idempotency_key,
        command=snapshot.commands[run.check],
        check=run.check,
        start_dependencies=snapshot.local_runner == "compose"
        and snapshot.start_dependencies[run.check],
        services=snapshot.services if snapshot.local_runner == "session" else [],
        failure_exit_codes=snapshot.failure_exit_codes.get(run.check),
        gitlab_profile="unit_lint" if run.check == "unit_lint" else "integration",
    ).model_dump(mode="json", exclude={"retry"})
    directory = run_directory(task, run.id)
    revision = (run.remote or {}).get("local_revision")
    if not revision or not (directory / "checkpoint.ready").is_file():
        raise ConflictError("Исходный снимок проверки недоступен; создайте новый прогон")
    run.status = "ci_error"
    run.error = reason
    restart_attempt(run)
    run.profile = snapshot.model_dump()
    run.provider = "tracker"
    # Используем снимок исходной опубликованной ревизии, а не текущую рабочую копию.
    run.revision = revision
    run.remote = {
        **(run.remote or {}),
        "fallback_reason": (
            f"{reason}. Полный локальный набор: {run.check}. "
            f"Проверяется исходный снимок {revision[:REVISION_DISPLAY_LENGTH]}."
        ),
        "state": "local_fallback",
        "executor_switches": 1,
    }
    run.identity = None
    run.status = "queued"
    run.cleanup_status = "pending"
    run.next_attempt_at = None
    run.started_at = run.finished_at = None
    run.execution_result = None
    run.error = None
    run.exit_code = None
    await db.commit()


def missing_test_only(error: Exception) -> bool:
    """
    Только однозначный отказ создания pipeline, не ошибки тестов или доступа.
    """
    if (
        not isinstance(error, GitlabRequestRejectedError)
        or error.status_code != HTTPStatus.BAD_REQUEST
    ):
        return False
    message = str(error).lower()
    return any(text in message for text in EMPTY_PIPELINE_MARKERS)


async def freeze_remote_source(task: Task, run: TestRun) -> str:
    """
    Снимок резерва сохраняется до доставки queued-прогона исполнителю.
    """
    directory = run_directory(task, run.id)
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / "local-checkpoint"
    if temporary.exists():
        await asyncio.to_thread(shutil.rmtree, temporary)
    source = Path(task_repos_path(task)) / run.repository_name
    copying = asyncio.create_task(asyncio.to_thread(freeze_snapshot, source, temporary))
    try:
        revision = await asyncio.shield(copying)
    except asyncio.CancelledError:
        await copying
        raise
    temporary.rename(directory / "checkpoint")
    (directory / "checkpoint.ready").touch()
    return revision
