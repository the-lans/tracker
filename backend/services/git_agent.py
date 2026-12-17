"""
Ограниченные сетевые Git-операции агента; credentials остаются в воркере.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import sqlalchemy as sa
from claude_agent_sdk.types import McpSdkServerConfig
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.app_logs import write_app_log
from app_logging.config import get_logger
from clients.gitlab import GitlabClient, project_path_from_git_url
from clients.host_tools import create_sdk_mcp_server, tool
from db.models.enums import AppLogLevel, MergeStatus, PermissionMode, RepositoryRole
from db.models.pipelines import Node, TaskNode
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.session import async_session_factory
from prompts.agent import GIT_CAPABILITIES_NOTE, GIT_READINESS_NOTE, GIT_TOOL_DESCRIPTIONS
from services.distributed_lock import LockNotAcquiredError, acquire_task_operation_lock
from services.errors import (
    AppError,
    ConflictError,
    ExternalServiceError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from services.git_credentials import HTTPS_TOKEN_KIND, gitlab_api_access
from services.git_ops import (
    _credential_environment,
    _deploy_key_env,
    _run_git,
    trusted_repository_env,
)
from services.git_snapshot import GitSnapshot
from services.plan_tools import plan_tool_permission
from services.redis_connection import redis_connection
from services.repository_validation import validate_branch_name
from services.session_heartbeat import require_session_owner
from services.task_status import MANUAL_REQUEST_STATUSES
from services.task_workspace import (
    GIT_PUSH_LOCK_OPERATION,
    GIT_PUSH_LOCK_TTL_SECONDS,
    load_task_repositories,
    resolve_repos_root,
    task_root,
)
from services.test_run_output import MCP_RESPONSE_BYTES

logger = get_logger("git_agent")

OPERATION_TIMEOUT_SECONDS = 240
_GITLAB_TIMEOUT_SECONDS = 20
_ACCESS_TIMEOUT_SECONDS = 30
_MR_TITLE_MAX_CHARS = 255
_MR_DESCRIPTION_MAX_CHARS = 50_000
_ERROR_TRACEBACK_FRAMES = 15
_SHA_PATTERN = r"[0-9a-f]{40}|[0-9a-f]{64}"
_GIT_TOOL_PREFIX = "mcp__tracker-git__"
_PUBLICATION_TOOLS = frozenset({"push", "ensure_merge_request"})
_RESULT_STATUSES = frozenset({"passed", "error", "blocked"})
_ARGUMENT_ERROR_CODES = frozenset({"invalid_arguments", "not_found"})
_GitCommand = Callable[..., Awaitable[str]]
_TaskRepositories = list[tuple[TaskRepository, Repository]]


@dataclass
class GitPublicationGuard:
    """Не превращаем незавершённый push/MR в зелёную ноду по тексту ответа."""

    default_branches: dict[str, tuple[str, str]] = field(default_factory=dict)
    failures: dict[tuple[str, str, str], str] = field(default_factory=dict)
    calls: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)

    def reset(self) -> None:
        self.failures.clear()
        self.calls.clear()

    def error(self) -> str | None:
        if self.calls:
            return "Публикация не завершена: отсутствует результат инструмента"
        return next(iter(self.failures.values()), None)

    def tool_started(self, call_id: str, name: str, args: dict[str, Any]) -> None:
        prefix = _GIT_TOOL_PREFIX
        if name.startswith(prefix) and name.removeprefix(prefix) in _PUBLICATION_TOOLS:
            self.calls[call_id] = (name.removeprefix(prefix), args)

    def tool_finished(self, call_id: str, *, error: bool, content: Any) -> None:
        call = self.calls.pop(call_id, None)
        if call is None:
            return
        name, args = call
        if isinstance(content, list):
            text = "".join(block.get("text", "") for block in content if isinstance(block, dict))
        else:
            text = content if isinstance(content, str) else ""
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict) or payload.get("status") not in _RESULT_STATUSES:
            payload = {"error": "Инструмент публикации не вернул подтверждённый результат"}
            if text.startswith("Input validation error"):
                payload["code"] = "invalid_arguments"
            error = True
        self.record(name, args, _response(payload, error=error))

    def record(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        if name not in _PUBLICATION_TOOLS:
            return
        payload = json.loads(result["content"][0]["text"])
        try:
            repository_id = str(uuid.UUID(str(args.get("repository_id", ""))))
        except ValueError:
            repository_id = ""
        if payload.get("code") in _ARGUMENT_ERROR_CODES:
            repository_id = ""
        source, target = self.default_branches.get(repository_id, ("", ""))
        if name == "push":
            source, target = "", source
        source = str(args.get("source_branch", source))
        target = str(args.get("target_branch", target))
        key = (name, repository_id, f"{source}:{target}" if repository_id else ":")
        if result.get("is_error"):
            message = payload.get("error") or "Инструмент публикации вернул ошибку"
            self.failures[key] = f"Публикация не завершена ({name}): {message}"
        else:
            self.failures.pop(key, None)
            self.failures.pop((name, "", ":"), None)


def repository_path(task: Task, repository: Repository) -> Path:
    """
    Не позволяем рабочему дереву перенаправить привилегированный Git за его пределы.
    """
    root = task_root(resolve_repos_root(), task)
    if repository.name in (".", "..") or Path(repository.name).name != repository.name:
        raise ValidationError("Недопустимое имя каталога репозитория")
    path = root / repository.name
    if path.parent != root or root.is_symlink() or path.is_symlink():
        raise ValidationError("Недопустимый каталог репозитория")
    metadata = path / ".git"
    if metadata.is_symlink() or not metadata.is_dir():
        raise ValidationError("Нужен обычный клон репозитория, без внешнего gitdir")
    for directory, dirs, files in os.walk(metadata):
        for name in [*dirs, *files]:
            entry = Path(directory) / name
            if entry.is_symlink():
                raise ValidationError("Символические ссылки внутри .git не поддерживаются")
            mode = entry.stat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValidationError("Специальные файлы внутри .git не поддерживаются")
    if any(
        (metadata / name).exists()
        for name in (
            "commondir",
            "objects/info/alternates",
            "objects/info/http-alternates",
        )
    ):
        raise ValidationError("Внешние Git-хранилища не поддерживаются")
    return path


def capabilities(repository: Repository, binding: TaskRepository) -> dict[str, Any]:
    credential = repository.git_credential
    api_configured = bool(
        credential
        and credential.gitlab_api_enabled
        and (credential.gitlab_api_token_encrypted or credential.kind == HTTPS_TOKEN_KIND)
    )
    return {
        "repository_id": str(repository.id),
        "name": repository.name,
        "role": binding.role.value,
        "branch": binding.branch_name,
        "base_branch": binding.base_branch,
        "push_allowed": binding.role is RepositoryRole.READ_WRITE,
        "explicit_push_target_supported": True,
        "explicit_merge_request_branches_supported": True,
        "merge_request_api_configured": api_configured,
        "checks": list((repository.test_profile or {}).get("commands", {})),
        "pushed_at": str(binding.pushed_at) if binding.pushed_at else None,
        "merge_status": binding.merge_status.value,
        "note": GIT_CAPABILITIES_NOTE,
    }


async def _remote_sha(branch: str, *, path: Path, env: dict[str, str]) -> str | None:
    _, output, _ = await _run_git(
        "ls-remote",
        "--heads",
        "origin",
        f"refs/heads/{branch}",
        cwd=path,
        env=env,
    )
    for line in output.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == f"refs/heads/{branch}":
            return sha
    return None


async def _check_access(
    *,
    repository: Repository,
    binding: TaskRepository,
    capability: str,
) -> dict[str, Any]:
    if capability not in ("git", "merge_request"):
        raise ValidationError("Выберите capability: git или merge_request")
    async with _deploy_key_env(repository) as env:
        _, output, _ = await _run_git(
            "ls-remote",
            "--heads",
            repository.git_url,
            f"refs/heads/{binding.base_branch}",
            cwd=Path("/tmp"),
            env=env,
        )
    if not any(
        line.endswith(f"\trefs/heads/{binding.base_branch}") for line in output.splitlines()
    ):
        raise NotFoundError("Базовая ветка отсутствует на Git-сервере")
    result: dict[str, Any] = {
        "git_read": "passed",
        "git_write": "not_verified",
        "merge_request_api": "not_checked",
    }
    if capability == "merge_request":
        api = gitlab_api_access(repository.git_credential)
        if api is None:
            raise ValidationError("GitLab API не настроен для публикации MR")
        async with httpx.AsyncClient(timeout=_GITLAB_TIMEOUT_SECONDS) as http:
            project = await GitlabClient(
                base_url=api.base_url,
                token=api.token,
                http_client=http,
            ).get_project(project_path_from_git_url(repository.git_url))
        result["merge_request_api"] = "read_passed_write_not_verified"
        result["project_id"] = project["id"]
    return result


async def _fetch_snapshot(
    *,
    git: _GitCommand,
    binding: TaskRepository,
    snapshot: GitSnapshot,
    env: dict[str, str],
    target_branch: str,
) -> dict[str, Any]:
    remote_sha: str | None = None
    for branch in dict.fromkeys((binding.base_branch, target_branch)):
        if branch == binding.base_branch or await _remote_sha(
            branch, path=snapshot.directory, env=env
        ):
            await git(
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            )
            if branch == target_branch:
                remote_sha = await git("rev-parse", f"refs/remotes/origin/{branch}")
        else:
            await git("update-ref", "-d", f"refs/remotes/origin/{branch}")
            snapshot.deleted_branches.add(branch)
    await snapshot.copy((binding.base_branch, target_branch))
    return {
        "remote_sha": remote_sha,
        "branch": target_branch,
        "base_sha": await git("rev-parse", f"refs/remotes/origin/{binding.base_branch}"),
        "head_sha": await git("rev-parse", "HEAD"),
    }


async def _check_worktree(
    *,
    git: _GitCommand,
    binding: TaskRepository,
    expected: str,
    snapshot: GitSnapshot,
    path: Path,
) -> None:
    if await git("symbolic-ref", "--short", "HEAD") != binding.branch_name:
        raise ConflictError("Рабочая ветка не соответствует ветке задачи")
    if await git("rev-parse", "HEAD") != expected:
        raise ConflictError("HEAD изменился после проверки; перечитайте SHA и проверки")
    _, dirty, _ = await _run_git(
        "-c",
        "core.bare=false",
        f"--work-tree={path}",
        "status",
        "--porcelain",
        "--untracked-files=no",
        "--ignore-submodules=all",
        cwd=snapshot.directory,
        env=_credential_environment(),
    )
    if dirty.strip():
        raise ConflictError("Есть незакоммиченные изменения отслеживаемых файлов")


async def _push_snapshot(
    *,
    git: _GitCommand,
    binding: TaskRepository,
    expected: str,
    snapshot: GitSnapshot,
    env: dict[str, str],
    args: dict[str, Any],
) -> None:
    await git(
        "fetch",
        "--no-tags",
        "origin",
        f"+refs/heads/{binding.base_branch}:refs/remotes/origin/{binding.base_branch}",
    )
    await snapshot.copy((binding.base_branch,))
    code, _, _ = await _run_git(
        "merge-base",
        "--is-ancestor",
        f"refs/remotes/origin/{binding.base_branch}",
        expected,
        cwd=snapshot.directory,
        env=env,
        check=False,
    )
    if code != 0:
        raise ConflictError(
            "Рабочая ветка не содержит актуальную базу; выполните rebase и проверки"
        )
    lease = _push_lease(binding.branch_name, args.get("expected_remote_sha", ""))
    await git("push", *lease, "origin", f"{expected}:refs/heads/{binding.branch_name}")


def _push_lease(branch: str, previous: str) -> list[str]:
    if previous and (not isinstance(previous, str) or not re.fullmatch(_SHA_PATTERN, previous)):
        raise ValidationError("Передайте полный ожидаемый SHA удалённой ветки")
    return [f"--force-with-lease=refs/heads/{branch}:{previous}"] if previous else []


async def _push_other_branch(
    *,
    git: _GitCommand,
    snapshot: GitSnapshot,
    env: dict[str, str],
    expected: str,
    target_branch: str,
    expected_remote_sha: str,
) -> dict[str, str]:
    """
    Публикуем коммит из общего Git-хранилища без переключения checkout задачи.
    """
    lease = _push_lease(target_branch, expected_remote_sha)
    await git("cat-file", "-e", f"{expected}^{{commit}}")
    await git("push", *lease, "origin", f"{expected}:refs/heads/{target_branch}")
    remote = await _remote_sha(target_branch, path=snapshot.directory, env=env)
    if remote != expected:
        raise ConflictError("Удалённая ветка не соответствует ожидаемому SHA")
    # Обновляем tracking ref только после подтверждения публикации.
    await git("update-ref", f"refs/remotes/origin/{target_branch}", expected)
    await snapshot.copy((target_branch,))
    return {"sha": expected, "remote_sha": remote, "branch": target_branch}


async def _ensure_merge_request(
    *,
    repository: Repository,
    expected: str,
    title: str,
    description: str,
    source_branch: str,
    target_branch: str,
) -> dict[str, Any]:
    api = gitlab_api_access(repository.git_credential)
    if api is None:
        raise ValidationError("GitLab API не настроен; Git-доступ не заменяет API-доступ для MR")
    if (
        not title.strip()
        or len(title) > _MR_TITLE_MAX_CHARS
        or len(description) > _MR_DESCRIPTION_MAX_CHARS
    ):
        raise ValidationError(
            f"Нужны заголовок до {_MR_TITLE_MAX_CHARS} символов "
            f"и описание до {_MR_DESCRIPTION_MAX_CHARS} символов"
        )
    async with httpx.AsyncClient(timeout=_GITLAB_TIMEOUT_SECONDS) as http:
        mr = await GitlabClient(
            base_url=api.base_url,
            token=api.token,
            http_client=http,
        ).ensure_merge_request(
            project_path=project_path_from_git_url(repository.git_url),
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description=description,
        )
    if mr.get("sha") != expected or mr.get("target_branch") != target_branch:
        raise ConflictError("MR не соответствует ожидаемому коммиту или целевой ветке")
    return {
        "url": mr["web_url"],
        "iid": mr["iid"],
        "sha": mr["sha"],
        "target_branch": mr["target_branch"],
    }


async def _report_failure(
    *,
    task_id: uuid.UUID,
    name: str,
    args: dict[str, Any],
    error: Exception,
) -> None:
    try:
        repository_id = str(uuid.UUID(str(args.get("repository_id", ""))))
    except ValueError:
        repository_id = None
    context = {
        "operation": name,
        "repository_id": repository_id,
        "code": getattr(error, "code", "git_internal_error"),
        "error_type": type(error).__name__,
        "exit_code": getattr(error, "exit_code", None),
        "traceback": [
            {"file": frame.filename, "line": frame.lineno, "function": frame.name}
            for frame in traceback.extract_tb(error.__traceback__, limit=-_ERROR_TRACEBACK_FRAMES)
        ],
    }
    message = error.message if isinstance(error, AppError) else "Сбой операции Git"
    logger.error("git_operation_failed", task_id=str(task_id), **context)
    await write_app_log(
        level=AppLogLevel.ERROR,
        source="git_agent",
        message=message,
        context=context,
        task_id=task_id,
    )


async def _readiness_response(
    *,
    db: AsyncSession,
    current: Task,
    repositories: _TaskRepositories,
) -> dict[str, Any]:
    task_id = current.id
    reports = []
    for binding, repository in repositories:
        report = capabilities(repository, binding)
        try:
            async with asyncio.timeout(_ACCESS_TIMEOUT_SECONDS):
                report.update(
                    await repository_operation(
                        "check_access",
                        task=current,
                        repository=repository,
                        binding=binding,
                        args={"capability": "git"},
                    )
                )
        except AppError as exc:
            await _report_failure(
                task_id=task_id,
                name="check_access",
                args={"repository_id": str(repository.id)},
                error=exc,
            )
            report.update(git_read="error", code=exc.code, error=exc.message)
        except TimeoutError as exc:
            await _report_failure(
                task_id=task_id,
                name="check_access",
                args={"repository_id": str(repository.id)},
                error=exc,
            )
            report.update(git_read="error", code="git_timeout")
        reports.append(report)
    pauses = (
        (
            await db.execute(
                sa.select(Node.name)
                .join(TaskNode, TaskNode.node_id == Node.id)
                .where(
                    TaskNode.task_id == task_id,
                    TaskNode.is_enabled.is_(True),
                    TaskNode.pause_after.is_(True),
                )
                .order_by(TaskNode.order_index)
            )
        )
        .scalars()
        .all()
    )
    return _response(
        {
            "repositories": reports,
            "intentional_pauses": list(pauses),
            "note": GIT_READINESS_NOTE,
        }
    )


async def _execute_operation(
    *,
    db: AsyncSession,
    current: Task,
    repositories: _TaskRepositories,
    name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    task_id = current.id
    selected = next(
        ((tr, repo) for tr, repo in repositories if repo.id == uuid.UUID(args["repository_id"])),
        None,
    )
    if selected is None:
        raise NotFoundError("Репозиторий не принадлежит задаче")
    binding, repository = selected
    if current.status not in MANUAL_REQUEST_STATUSES:
        raise ConflictError("Задача больше не принимает операции сессии")
    if current.current_permission_mode is PermissionMode.PLAN:
        decision = plan_tool_permission(f"mcp__tracker-git__{name}", args)
        if not decision.allow:
            raise ForbiddenError(decision.message)
    async with (
        redis_connection() as redis,
        acquire_task_operation_lock(
            redis,
            task_id=task_id,
            operation=GIT_PUSH_LOCK_OPERATION,
            ttl_seconds=GIT_PUSH_LOCK_TTL_SECONDS,
        ),
        asyncio.timeout(OPERATION_TIMEOUT_SECONDS),
    ):
        await require_session_owner()
        payload = await repository_operation(
            name,
            task=current,
            repository=repository,
            binding=binding,
            args=args,
        )
        if name == "push" and payload["branch"] == binding.branch_name:
            binding.pushed_at = datetime.now(UTC)
            if binding.merge_status is MergeStatus.NOT_PUSHED:
                binding.merge_status = MergeStatus.PUSHED
            await db.commit()
    return _response({"status": "passed", "repository_id": str(repository.id), **payload})


async def repository_operation(
    name: str,
    *,
    task: Task,
    repository: Repository,
    binding: TaskRepository,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Аргументы Git и remote задаёт Tracker, а не модель."""
    if name == "check_access":
        return await _check_access(
            repository=repository,
            binding=binding,
            capability=args.get("capability", "git"),
        )
    validate_branch_name(binding.branch_name)
    validate_branch_name(binding.base_branch)
    target_branch = args.get("target_branch", binding.branch_name)
    validate_branch_name(target_branch)
    source_branch = args.get("source_branch", binding.branch_name)
    validate_branch_name(source_branch)
    if name == "ensure_merge_request":
        target_branch = args.get("target_branch", binding.base_branch)
        validate_branch_name(target_branch)
        if source_branch == target_branch:
            raise ValidationError("Исходная и целевая ветки MR должны различаться")
    other_branch = name == "push" and target_branch != binding.branch_name
    custom_mr = name == "ensure_merge_request" and (
        source_branch != binding.branch_name or target_branch != binding.base_branch
    )
    if name in _PUBLICATION_TOOLS:
        if binding.role is not RepositoryRole.READ_WRITE:
            raise ForbiddenError("Репозиторий доступен только для чтения")
        if binding.branch_name == binding.base_branch and not (other_branch or custom_mr):
            raise ForbiddenError("Публикация напрямую в базовую ветку запрещена")
        if not re.fullmatch(_SHA_PATTERN, args["expected_sha"]):
            raise ValidationError("Передайте полный SHA проверенного коммита")
    path = await asyncio.to_thread(repository_path, task, repository)
    async with trusted_repository_env(repository, path) as (snapshot, env):
        network_path = snapshot.directory

        async def git(*parts: str) -> str:
            _, output, _ = await _run_git(*parts, cwd=network_path, env=env)
            return output.strip()

        if name == "fetch":
            return await _fetch_snapshot(
                git=git, binding=binding, snapshot=snapshot, env=env, target_branch=target_branch
            )
        if name not in _PUBLICATION_TOOLS:
            raise ValidationError("Неизвестная Git-операция")
        expected = args["expected_sha"]
        if other_branch:
            return await _push_other_branch(
                git=git,
                snapshot=snapshot,
                env=env,
                expected=expected,
                target_branch=target_branch,
                expected_remote_sha=args.get("expected_remote_sha", ""),
            )
        if not custom_mr:
            await _check_worktree(
                git=git,
                binding=binding,
                expected=expected,
                snapshot=snapshot,
                path=path,
            )
        if name == "push":
            await _push_snapshot(
                git=git,
                binding=binding,
                expected=expected,
                snapshot=snapshot,
                env=env,
                args=args,
            )
        remote = await _remote_sha(
            source_branch if custom_mr else binding.branch_name, path=network_path, env=env
        )
        if remote != expected:
            raise ConflictError("Удалённая ветка не соответствует ожидаемому SHA")
        if name == "push":
            await snapshot.copy((binding.branch_name,))
            return {"sha": expected, "remote_sha": remote, "branch": binding.branch_name}
    return await _ensure_merge_request(
        repository=repository,
        expected=expected,
        title=args["title"],
        description=args["description"],
        source_branch=source_branch,
        target_branch=target_branch,
    )


def _response(payload: dict[str, Any], *, error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False)
    if len(text.encode("utf-8")) > MCP_RESPONSE_BYTES:
        error = True
        text = json.dumps(
            {
                "status": "error",
                "code": "response_too_large",
                "error": "Ответ слишком велик; запросите отдельный репозиторий",
            },
            ensure_ascii=False,
        )
    return {"is_error": error, "content": [{"type": "text", "text": text}]}


def _error_response(
    *,
    code: str,
    message: str,
    retryable: bool | None = None,
    status: str = "error",
) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": status, "code": code, "error": message}
    if retryable is not None:
        payload["retryable"] = retryable
    return _response(payload, error=True)


async def build_git_tools(
    task: Task, *, publication_guard: GitPublicationGuard | None = None
) -> McpSdkServerConfig:
    task_id = task.id

    async def handle(name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            await require_session_owner()
            async with async_session_factory() as db:
                current = await db.get(Task, task_id)
                if current is None:
                    raise NotFoundError("Задача не найдена")
                repositories = await load_task_repositories(db, task_id)
                if publication_guard is not None:
                    publication_guard.default_branches.update(
                        {
                            str(repo.id): (tr.branch_name, tr.base_branch)
                            for tr, repo in repositories
                        }
                    )
                if name == "repositories":
                    return _response(
                        {"repositories": [capabilities(repo, tr) for tr, repo in repositories]}
                    )
                if name == "readiness":
                    return await _readiness_response(
                        db=db, current=current, repositories=repositories
                    )
                return await _execute_operation(
                    db=db,
                    current=current,
                    repositories=repositories,
                    name=name,
                    args=args,
                )
        except LockNotAcquiredError:
            return _error_response(
                code="git_busy",
                message="Другая Git-операция ещё выполняется",
                retryable=True,
                status="blocked",
            )
        except TimeoutError as exc:
            await _report_failure(task_id=task_id, name=name, args=args, error=exc)
            return _error_response(
                code="git_timeout",
                message="Превышено время Git-операции; проверьте результат перед повтором",
                retryable=True,
            )
        except AppError as exc:
            if isinstance(exc, (ExternalServiceError, ConflictError)):
                await _report_failure(task_id=task_id, name=name, args=args, error=exc)
            return _error_response(
                code=exc.code, message=exc.message, retryable=getattr(exc, "is_transient", False)
            )
        except OSError as exc:
            await _report_failure(task_id=task_id, name=name, args=args, error=exc)
            return _error_response(
                code="git_workspace_unavailable",
                message="Git или рабочий каталог недоступен; проверьте окружение задачи",
                retryable=False,
            )
        except (ValueError, KeyError, TypeError):
            return _error_response(
                code="invalid_arguments", message="Некорректные аргументы Git-инструмента"
            )
        except Exception as exc:
            # SDK иначе вернёт str(exc) модели без безопасной диагностики в журнале.
            await _report_failure(task_id=task_id, name=name, args=args, error=exc)
            return _error_response(
                code="git_internal_error",
                message="Внутренняя ошибка Git-операции; подробности в журнале администратора",
                retryable=True,
            )

    definitions: dict[str, dict[str, Any]] = {
        "readiness": {},
        "repositories": {},
        "check_access": {"repository_id": str, "capability": str},
        "fetch": {
            "type": "object",
            "properties": {
                "repository_id": {"type": "string"},
                "target_branch": {"type": "string"},
            },
            "required": ["repository_id"],
            "additionalProperties": False,
        },
        "push": {
            "type": "object",
            "properties": {
                "repository_id": {"type": "string"},
                "expected_sha": {"type": "string"},
                "expected_remote_sha": {"type": "string"},
                "target_branch": {"type": "string"},
            },
            "required": ["repository_id", "expected_sha"],
            "additionalProperties": False,
        },
        "ensure_merge_request": {
            "type": "object",
            "properties": {
                key: {"type": "string"}
                for key in (
                    "repository_id",
                    "expected_sha",
                    "title",
                    "description",
                    "source_branch",
                    "target_branch",
                )
            },
            "required": ["repository_id", "expected_sha", "title", "description"],
            "additionalProperties": False,
        },
    }
    tools = []
    for name, schema in definitions.items():

        async def handler(args: dict[str, Any], method: str = name) -> dict[str, Any]:
            return await handle(method, args)

        tools.append(tool(name, GIT_TOOL_DESCRIPTIONS[name], schema)(handler))
    return create_sdk_mcp_server(name="tracker-git", tools=tools)
