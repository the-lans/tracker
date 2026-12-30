"""
Общий жизненный цикл проверок из API, нод и инструментов агента.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import shutil
import signal
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app_logging.config import get_logger
from db.models.enums import TaskStatus
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from db.session import async_session_factory
from services import (
    test_admission,
    test_build_preparation,
    test_builder,
    test_memory_history,
    test_service_pool,
)
from services.ci_log_files import LogWriter, log_relative
from services.ci_log_files import redact as redact
from services.ci_turn_gate import gate_key, request_key, reservation_key
from services.claude_config import resolve_sessions_root
from services.distributed_lock import (
    LockNotAcquiredError,
    acquire_task_operation_lock,
    lock_key,
    wait_for_lock,
)
from services.docker_mounts import mount_args, resolve_root_mount
from services.errors import ConflictError, NotFoundError, ValidationError
from services.redis_connection import redis_connection
from services.task_artifacts import resolve_user_files_root, task_artifacts_dir
from services.task_workspace import prepare_task_workspace, resolve_repos_root, task_repos_path
from services.test_attempts import attempt_number, report_directory
from services.test_build_cache import build_cache
from services.test_build_context import prepare_local_base_images
from services.test_command_checks import session_check_config
from services.test_preflight import validate_docker_storage, validate_environment, validate_storage
from services.test_processes import capture_command
from services.test_profile_types import TestExecutionProfile
from services.test_pytest_diagnostics import FailureStream, reporter_command, reporter_volume
from services.test_resources import (
    TestResourceBudget,
    limit_test_services,
    memory_bytes,
)
from services.test_run_lock import execution_lock
from services.test_run_metrics import (
    DIAGNOSTICS_TIMEOUT_SECONDS,
    SAMPLE_INTERVAL_SECONDS,
    RunResources,
    TestRunMonitor,
    diagnose_result,
    stop_sampling,
)
from services.test_run_queries import identical_run
from services.test_run_recovery import (
    INFRA_RETRY_DELAY_SECONDS,
    MAX_INFRA_RETRIES,
    TRANSIENT_REASONS,
    can_retry,
    transient_infrastructure_error,
)
from services.test_run_results import (
    ACTIVE_RUN_STATUSES,
    FINALIZATION_TIMEOUT_SECONDS,
    FINALIZATION_WARNING_TTL_SECONDS,
    MAX_FINALIZATION_TIMEOUT_SECONDS,
    MIN_FINALIZATION_TIMEOUT_SECONDS,
    RESULT_ERROR_CHARS,
    RESULT_WRITE_ATTEMPTS,
    RESULT_WRITE_RETRY_DELAY_SECONDS,
    ExecutionResult,
)

SERVICE_FIELDS = frozenset(
    {
        "image",
        "build",
        "command",
        "entrypoint",
        "environment",
        "env_file",
        "healthcheck",
        "volumes",
        "networks",
        "depends_on",
        "working_dir",
        "user",
        "init",
        "read_only",
        "tmpfs",
        "labels",
        "ports",
        "container_name",
        "restart",
        "profiles",
        "deploy",
        "pull_policy",
        "platform",
        "hostname",
        "domainname",
        "stop_grace_period",
        "stop_signal",
        "logging",
        "tty",
        "stdin_open",
        "mem_limit",
        "mem_reservation",
        "mem_swappiness",
        "memswap_limit",
        "cpus",
        "cpu_count",
        "cpu_percent",
        "cpu_shares",
        "cpu_period",
        "cpu_quota",
        "cpu_rt_runtime",
        "cpu_rt_period",
        "cpuset",
        "shm_size",
        "cap_drop",
        "ulimits",
        "pids_limit",
        "dns",
        "dns_search",
        "dns_opt",
        "extra_hosts",
        "expose",
        "attach",
        "annotations",
        "scale",
        "develop",
    }
)

DOCKER_ENVIRONMENT_FIELDS = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
        "SSL_CERT_FILE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    }
)

BUILD_FIELDS = frozenset(
    {
        "context",
        "dockerfile",
        "dockerfile_inline",
        "args",
        "target",
        "labels",
        "additional_contexts",
        "no_cache",
        "pull",
        "platforms",
        "shm_size",
        "extra_hosts",
        "ulimits",
        "provenance",
        "sbom",
        "network",
        "ssh",
        "secrets",
        "privileged",
        "entitlements",
    }
)

logger = get_logger("test_runs")

ACTIVE_STATUSES = ACTIVE_RUN_STATUSES
LOCAL_FAILURE_STATUSES = ("failed", "ci_error", "check_error")
MAX_LOG_BYTES = 1_000_000
RUN_DIRECTORY = ".tracker-test-runs"
STALE_SECONDS = 120
RECOVERY_BATCH_SIZE = 100
RECOVERY_MAX_BATCHES = 10
EXECUTING_STATUSES = ("agent", "preparing", "running")
POLL_SECONDS = 1
LOG_CHUNK_BYTES = 8192
LOG_DRAIN_TIMEOUT_SECONDS = 5
ERROR_OUTPUT_CHARS = 4000
DOCKER_COMMAND_TIMEOUT_SECONDS = 60
WORKSPACE_LOCK_SECONDS = 300
WORKSPACE_WAIT_SECONDS = 120
CLEANUP_LOCK_SECONDS = 600
DEPENDENCY_WAIT_SECONDS = 120
DEPENDENCY_HEALTH_RETRIES = 60
RUN_HEARTBEAT_SECONDS = 5
CI_RETRY_MIN_SECONDS = 1
CI_LIMIT_RECHECK_SECONDS = 30
COMPOSE_RENDER_IMAGE = "docker:27.5.1-cli"
COMPOSE_RENDER_MEMORY = "512m"
COMPOSE_RENDER_CPUS = "1"
COMPOSE_RENDER_MEMORY_BYTES = memory_bytes(COMPOSE_RENDER_MEMORY)


_CI_COMMAND_EXIT_CODES = frozenset({125, 126, 127})
_SIGNAL_EXIT_CODE_BASE = 128
_WRITABLE_DIRECTORY_MODE = 0o777
_WRITABLE_FILE_MODE = 0o666
_PERMISSION_BITS = 0o777
_BUILDER_DRIVER = "docker-container"
_BUILDER_CONFIG_NAME = "buildkit.toml"
_BUILDER_CONFIG = "[worker.oci]\n  max-parallelism = 1\n"


def run_directory(task: Task, run_id: uuid.UUID) -> Path:
    return Path(task_repos_path(task)) / RUN_DIRECTORY / str(run_id)


def project_name(run_id: uuid.UUID) -> str:
    return f"tracker-check-{run_id.hex}"


async def create_run(
    *,
    db: AsyncSession,
    task: Task,
    repository_id: uuid.UUID,
    check: str,
    source: str,
    idempotency_key: uuid.UUID,
    commit: bool = True,
    profile_snapshot: dict[str, Any] | None = None,
    identity: str | None = None,
    revision: str | None = None,
    provider: str = "tracker",
) -> TestRun:
    existing = await db.scalar(
        sa.select(TestRun).where(
            TestRun.task_id == task.id,
            TestRun.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        if (
            existing.provider != provider
            or existing.repository_id != repository_id
            or existing.check != check
            or existing.profile.get("command_request")
            != (profile_snapshot or {}).get("command_request")
        ):
            raise ConflictError("Ключ повторного запуска уже используется другой проверкой")
        return existing
    locked = await db.scalar(
        sa.select(Task)
        .where(Task.id == task.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise NotFoundError("Задача не найдена")
    if identity is not None:
        duplicate = await db.scalar(identical_run(task.id, identity))
        if duplicate is not None:
            if commit:
                await db.commit()
            return duplicate
    if source != "manual" and locked.status in (TaskStatus.DONE, TaskStatus.ARCHIVED):
        raise ConflictError("Автоматический запуск проверки у завершённой задачи недоступен")
    repository = await db.scalar(
        sa.select(Repository)
        .join(
            TaskRepository,
            TaskRepository.repository_id == Repository.id,
        )
        .where(Repository.id == repository_id, TaskRepository.task_id == task.id)
    )
    if repository is None:
        raise NotFoundError("Репозиторий не привязан к задаче")
    if profile_snapshot is None and repository.test_profile is None:
        raise ValidationError("В настройках репозитория не задан профиль тестирования")
    profile = TestExecutionProfile.model_validate(profile_snapshot or repository.test_profile)
    if check not in profile.commands:
        raise ValidationError("Проверка отсутствует в профиле репозитория")
    if source == "ci-agent" and check == "unit":
        profile.commands["unit"] = (
            "tracker_ci_unit_exit=0\n"
            f"(\n{profile.commands['unit']}\n) || tracker_ci_unit_exit=$?\n"
            "tracker_ci_lint_exit=0\n"
            f"(\n{profile.commands['lint']}\n) || tracker_ci_lint_exit=$?\n"
            "printf 'Unit exit code: %s; lint exit code: %s\\n' "
            '"$tracker_ci_unit_exit" "$tracker_ci_lint_exit"\n'
            'if [ "$tracker_ci_unit_exit" -ne 0 ]; then exit "$tracker_ci_unit_exit"; fi\n'
            'exit "$tracker_ci_lint_exit"'
        )
    # Новый ручной прогон может создать артефакты уже очищенной архивной задачи.
    locked.artifacts_cleaned_at = None
    values: dict[str, Any] = dict(
        id=uuid.uuid4(),
        identity=identity,
        revision=revision,
        provider=provider,
        task_id=task.id,
        repository_id=repository.id,
        idempotency_key=idempotency_key,
        check=check,
        source=source,
        profile=profile.model_dump(),
        repository_name=repository.name,
        status="queued",
        cleanup_status="pending",
        logs="",
        report_files=[],
        cancel_requested=False,
    )
    await db.execute(
        insert(TestRun)
        .values(**values)
        .on_conflict_do_nothing(
            index_elements=["task_id", "idempotency_key"],
        )
    )
    if commit:
        await db.commit()
    result = await db.scalar(
        sa.select(TestRun).where(
            TestRun.task_id == task.id,
            TestRun.idempotency_key == idempotency_key,
        )
    )
    assert result is not None
    if (
        result.provider != provider
        or result.repository_id != repository_id
        or result.check != check
        or result.profile.get("command_request") != (profile_snapshot or {}).get("command_request")
    ):
        raise ConflictError("Ключ повторного запуска уже используется другой проверкой")
    return result


async def update_run(run_id: uuid.UUID, *, only_active: bool = False, **values: Any) -> None:
    statement = sa.update(TestRun).where(TestRun.id == run_id)
    if only_active:
        statement = statement.where(TestRun.status.in_(EXECUTING_STATUSES))
    async with async_session_factory() as db:
        await db.execute(statement.values(**values))
        await db.commit()


async def cancelled(run_id: uuid.UUID) -> bool:
    async with async_session_factory() as db:
        return bool(
            await db.scalar(sa.select(TestRun.cancel_requested).where(TestRun.id == run_id))
        )


class RunCancelled(Exception):
    pass


class ComposeExecutor:
    def __init__(self, run: TestRun, directory: Path, *, task_code: str | None = None) -> None:
        self.admission: dict[str, Any] | None = None
        self.run = run
        self.directory = directory
        self.logs = run.logs
        self.task_code = task_code
        self.archive_failed = False
        self.archive_created = False
        self.resource_monitor: TestRunMonitor | None = None
        self.pytest_failures = FailureStream(
            redact=lambda text: redact(text, self.run.profile.get("environment", {}))
        )
        self.pytest_reporter = False

        self.environment = {
            key: value for key, value in os.environ.items() if key in DOCKER_ENVIRONMENT_FIELDS
        }
        # Compose получает явно заданные файлы и собственное имя проекта.
        self.environment.pop("COMPOSE_FILE", None)
        self.environment.pop("COMPOSE_PROJECT_NAME", None)
        self.environment["COMPOSE_PARALLEL_LIMIT"] = "1"
        self.environment["COMPOSE_BAKE"] = "false"

    @property
    def log_artifact(self) -> str | None:
        if self.archive_created and not self.archive_failed:
            return log_relative(self.run.id, attempt_number(self.run))
        return None

    async def command(self, args: list[str], *, capture: bool = False) -> str:
        archive = None
        if self.task_code:
            try:
                archive = LogWriter(
                    self.task_code,
                    self.run.id,
                    self.run.profile.get("environment", {}),
                    attempt=attempt_number(self.run),
                )
                self.archive_created = True
            except OSError:
                self.archive_failed = True
                raise
        try:
            return await self._command(args, capture=capture, archive=archive)
        finally:
            if archive:
                try:
                    archive.close()
                except OSError:
                    self.archive_failed = True
                    raise

    async def _command(
        self,
        args: list[str],
        *,
        capture: bool,
        archive: LogWriter | None,
    ) -> str:
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=self.directory,
            env=self.environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if capture else asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        logger.info(
            "test_command_started",
            run_id=str(self.run.id),
            task_id=str(self.run.task_id),
            pid=process.pid,
        )
        output = bytearray()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        async def append(text: str, *, final: bool = False) -> None:
            previous_failures = self.pytest_failures.count
            self.pytest_failures.feed(text)
            if archive:
                try:
                    text = archive.write(text, final=final)
                except OSError:
                    self.archive_failed = True
                    raise
            else:
                text = redact(text, self.run.profile.get("environment", {}))
            if self.resource_monitor is not None:
                self.resource_monitor.snapshot.pytest_failures = list(self.pytest_failures.failures)
                self.resource_monitor.snapshot.pytest_failure_count = self.pytest_failures.count
            self.logs = (self.logs + text)[-MAX_LOG_BYTES:]
            values: dict[str, Any] = {"logs": self.logs}
            if (
                self.resource_monitor is not None
                and self.pytest_failures.count != previous_failures
            ):
                values["resource_usage"] = self.resource_monitor.snapshot.model_dump(mode="json")
            await update_run(self.run.id, **values)

        async def read() -> None:
            try:
                assert process.stdout is not None
                while chunk := await process.stdout.read(LOG_CHUNK_BYTES):
                    output.extend(chunk)
                    if not capture and len(output) > MAX_LOG_BYTES:
                        del output[:-MAX_LOG_BYTES]
                    if not capture:
                        await append(decoder.decode(chunk))
                if not capture:
                    await append(decoder.decode(b"", final=True), final=True)
            except BaseException:
                self.archive_failed = True
                raise

        reader = asyncio.create_task(read())
        stderr_reader = (
            asyncio.create_task(process.stderr.read()) if process.stderr is not None else None
        )
        stderr = b""
        stderr_saved = False
        try:
            while process.returncode is None:
                if reader.done():
                    await reader
                if await cancelled(self.run.id):
                    raise RunCancelled
                await update_run(self.run.id, heartbeat_at=datetime.now(UTC))
                try:
                    await asyncio.wait_for(process.wait(), POLL_SECONDS)
                except TimeoutError:
                    continue
            await reader
            if stderr_reader is not None:
                stderr = await stderr_reader
                if stderr:
                    await append(stderr.decode(errors="replace"), final=True)
                stderr_saved = True
        finally:
            if process.returncode is None:
                logger.warning(
                    "test_command_terminated",
                    run_id=str(self.run.id),
                    task_id=str(self.run.task_id),
                    pid=process.pid,
                    signal="SIGKILL",
                    initiator="tracker",
                )
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            if not reader.done():
                try:
                    await asyncio.wait_for(asyncio.shield(reader), LOG_DRAIN_TIMEOUT_SECONDS)
                except Exception:
                    # Любая ошибка чтения/БД означает неполный архив; исходный сбой сохраняется.
                    self.archive_failed = True
            if not reader.done():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
            if reader.cancelled() or reader.exception() is not None:
                self.archive_failed = True
                # После ошибки читателя оставшиеся байты иначе удерживают process.wait().
                assert process.stdout is not None
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(process.stdout.read(), LOG_DRAIN_TIMEOUT_SECONDS)
            if stderr_reader is not None and not stderr_saved:
                try:
                    remaining = await asyncio.wait_for(
                        asyncio.shield(stderr_reader),
                        LOG_DRAIN_TIMEOUT_SECONDS,
                    )
                    if remaining:
                        await append(remaining.decode(errors="replace"), final=True)
                except Exception:
                    self.archive_failed = True
            if stderr_reader is not None and not stderr_reader.done():
                stderr_reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stderr_reader
            await asyncio.wait_for(process.wait(), LOG_DRAIN_TIMEOUT_SECONDS)
        logger.info(
            "test_command_finished",
            run_id=str(self.run.id),
            task_id=str(self.run.task_id),
            pid=process.pid,
            exit_code=process.returncode,
        )
        text = output.decode(errors="replace")
        if process.returncode:
            text += stderr.decode(errors="replace")
            raise ComposeFailed(
                process.returncode,
                redact(
                    text[-ERROR_OUTPUT_CHARS:],
                    self.run.profile.get(
                        "environment",
                        {},
                    ),
                ),
            )
        return text

    def compose(self, *args: str) -> list[str]:
        return [
            "docker",
            "compose",
            "--project-name",
            project_name(self.run.id),
            "--file",
            str(self.directory / "compose.json"),
            *args,
        ]


class ComposeFailed(Exception):
    def __init__(self, exit_code: int, output: str):
        self.exit_code = exit_code
        self.phase: str | None = None
        super().__init__(f"Код возврата {exit_code}. {output}")


def inside(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValidationError("Путь выходит за пределы репозитория")
    return path


def snapshot_repository(source: Path, target: Path) -> None:
    if not (source / ".git").exists():
        raise ValidationError("Рабочая копия репозитория ещё не подготовлена")
    shutil.copytree(
        source,
        target,
        symlinks=True,
        ignore=shutil.ignore_patterns(
            ".git",
            ".venv",
            "node_modules",
            "__pycache__",
            RUN_DIRECTORY,
            "tmp",
            ".env",
            ".env.local",
        ),
    )


def prepare_check_snapshot(source: Path, directory: Path) -> None:
    checkpoint = directory / "checkpoint"
    ready = directory / "checkpoint.ready"
    if not ready.is_file():
        if checkpoint.exists():
            shutil.rmtree(checkpoint)
        snapshot_repository(source, checkpoint)
        ready.touch()
    snapshot = directory / "source"
    if snapshot.exists():
        shutil.rmtree(snapshot)
    shutil.copytree(checkpoint, snapshot, symlinks=True)


def make_snapshot_mount_writable(source: Path, snapshot: Path) -> None:
    """
    Разрешить запись любому UID контейнера только внутри одноразового снимка.
    """
    paths = [source]
    if source.is_dir():
        paths.extend(source.rglob("*"))
    for path in paths:
        if path.is_symlink() or not path.resolve().is_relative_to(snapshot.resolve()):
            continue
        mode = path.stat().st_mode & _PERMISSION_BITS
        path.chmod(mode | (_WRITABLE_DIRECTORY_MODE if path.is_dir() else _WRITABLE_FILE_MODE))


def failed_run_status(
    *,
    executing: bool,
    exit_code: int,
    failure_exit_codes: list[int] | None = None,
) -> str:
    """
    Достоверный результат определяется контрактом команды, а не её текстом.
    """
    if (
        not executing
        or exit_code in _CI_COMMAND_EXIT_CODES
        or exit_code < 0
        or exit_code >= _SIGNAL_EXIT_CODE_BASE
    ):
        return "ci_error"
    if exit_code in (failure_exit_codes or []):
        return "failed"
    return "check_error"


async def container_exit_reason(run_id: uuid.UUID) -> str:
    """
    OOM подтверждается состоянием Docker; положительный код сам по себе не доказывает сигнал.
    """
    try:
        raw = await docker_command(
            "inspect", "--format", "{{json .State}}", f"{project_name(run_id)}-run"
        )
        state = json.loads(raw)
        if isinstance(state, dict) and state.get("OOMKilled") is True:
            return "oom_killed"
    except (RuntimeError, OSError, TimeoutError, ValueError):
        pass
    return "unknown_exit"


async def isolated_config(
    config: dict[str, Any],
    *,
    snapshot: Path,
    run_id: uuid.UUID,
    main_service: str | None = None,
    budget: TestResourceBudget | None = None,
) -> dict[str, Any]:
    """
    Преобразует Compose в окружение без общих портов, сетей и данных.
    """
    name = project_name(run_id)
    mount = await resolve_root_mount(resolve_repos_root())
    volumes: dict[str, Any] = {}
    for key, value in config.get("volumes", {}).items():
        if value and value.get("external"):
            raise ValidationError("В тестовом окружении недоступны внешние тома")
        volumes[key] = {
            "name": f"{name}-{key}",
            "labels": {"tracker.test_run": str(run_id)},
        }
    networks: dict[str, Any] = {}
    for key, value in config.get("networks", {"default": {}}).items():
        if value and value.get("external"):
            raise ValidationError("В тестовом окружении недоступны внешние сети")
        networks[key] = {
            "name": f"{name}-{key}",
            "labels": {"tracker.test_run": str(run_id)},
        }
    if config.get("configs") or config.get("secrets"):
        raise ValidationError("Для тестов передайте настройки через environment и env_file")
    for service_name, service in config["services"].items():
        unsupported = set(service) - SERVICE_FIELDS
        if unsupported:
            raise ValidationError(
                "Профиль содержит неподдерживаемые параметры: " + ", ".join(sorted(unsupported)),
            )
        if service.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices"):
            raise ValidationError("Профиль тестов не поддерживает устройства хоста")
        for field in ("container_name", "ports", "restart", "profiles"):
            service.pop(field, None)
        deploy = service.get("deploy", {})
        service["deploy"] = {"resources": deploy["resources"]} if "resources" in deploy else {}
        for env_file in service.get("env_file", []):
            filename = env_file["path"] if isinstance(env_file, dict) else env_file
            if not Path(filename).resolve().is_relative_to(snapshot.resolve()):
                raise ValidationError("Файл окружения должен находиться внутри снимка")
        service["restart"] = "no"
        image = service.get("image", "").split("/")[-1].split(":")[0]
        checks = {
            "postgres": ["CMD-SHELL", 'pg_isready -U "$${POSTGRES_USER:-postgres}"'],
            "mysql": ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1", "--silent"],
            "redis": ["CMD", "redis-cli", "ping"],
        }
        if image in checks and "healthcheck" not in service:
            service["healthcheck"] = {
                "test": checks[image],
                "interval": "2s",
                "timeout": "5s",
                "retries": DEPENDENCY_HEALTH_RETRIES,
            }
        service["labels"] = {
            **service.get("labels", {}),
            "tracker.test_run": str(run_id),
        }
        if service.get("build"):
            build = service["build"]
            if isinstance(build, str):
                build = {"context": build}
                service["build"] = build
            unsupported_build = set(build) - BUILD_FIELDS
            if unsupported_build:
                raise ValidationError(
                    "Сборка тестов содержит неподдерживаемые параметры: "
                    + ", ".join(sorted(unsupported_build)),
                )
            context = Path(build.get("context", snapshot)).resolve()
            if not context.is_relative_to(snapshot.resolve()):
                raise ValidationError("Контекст сборки должен находиться внутри репозитория")
            dockerfile = Path(build.get("dockerfile", "Dockerfile"))
            if not (context / dockerfile).resolve().is_relative_to(snapshot.resolve()):
                raise ValidationError("Dockerfile должен находиться внутри снимка")
            if (
                build.get("ssh")
                or build.get("secrets")
                or build.get("entitlements")
                or build.get("privileged")
                or build.get("network") not in (None, "default")
            ):
                raise ValidationError("Сборка тестов не поддерживает доступы хоста")
            for additional in build.get("additional_contexts", {}).values():
                if not Path(additional).resolve().is_relative_to(snapshot.resolve()):
                    raise ValidationError("Контекст сборки должен находиться внутри снимка")
        mounts = []
        for index, entry in enumerate(service.get("volumes", [])):
            entry = dict(entry)
            if entry["type"] != "bind":
                mounts.append(entry)
                continue
            source = Path(entry["source"]).resolve()
            if not source.is_relative_to(snapshot.resolve()):
                raise ValidationError("Монтировать можно только файлы снимка репозитория")
            if not source.exists():
                source.mkdir(parents=True, exist_ok=True)
            if not entry.get("read_only", False):
                make_snapshot_mount_writable(source, snapshot)
            if mount is not None and mount.type == "volume":
                key = f"source-{service_name}-{index}"
                volumes[key] = {"external": True, "name": mount.name}
                entry = {
                    "type": "volume",
                    "source": key,
                    "target": entry["target"],
                    "read_only": entry.get("read_only", False),
                    "volume": {
                        "subpath": source.relative_to(resolve_repos_root().resolve()).as_posix(),
                        "nocopy": True,
                    },
                }
            elif mount is not None:
                entry["source"] = str(
                    Path(mount.source) / source.relative_to(resolve_repos_root().resolve()),
                )
            mounts.append(entry)
        service["volumes"] = mounts
    limit_test_services(
        config["services"],
        budget or TestResourceBudget.from_environment(),
        main_service=main_service,
    )
    for service_name, service in config["services"].items():
        if service.get("build"):
            service["image"] = f"{name}-{service_name}:latest"
    return {
        "name": name,
        "services": config["services"],
        "volumes": volumes,
        "networks": networks,
    }


def select_test_services(
    config: dict[str, Any], selected: str, *, start_dependencies: bool = True
) -> dict[str, Any]:
    """
    Выбранный сервис и его транзитивные зависимости; остальные не расходуют бюджет.
    """
    services = config.get("services", {})
    required: set[str] = set()
    if not start_dependencies and selected in services:
        services = {selected: {**services[selected], "depends_on": {}}}

    def visit(name: str) -> None:
        if name in required:
            return
        if name not in services:
            raise ValidationError("Сервис выполнения или его зависимость отсутствует в Compose")
        required.add(name)
        dependencies = services[name].get("depends_on", {})
        for dependency in dependencies:
            options = dependencies[dependency] if isinstance(dependencies, dict) else {}
            if dependency not in services and options.get("required") is False:
                continue
            visit(dependency)

    visit(selected)
    result = {
        **config,
        "services": {name: service for name, service in services.items() if name in required},
    }
    return prune_unused_resources(result)


def prune_unused_resources(config: dict[str, Any]) -> dict[str, Any]:
    """
    Оставляет глобальные ресурсы только выбранных сервисов.
    """
    used: dict[str, set[str]] = {
        key: set() for key in ("volumes", "networks", "configs", "secrets")
    }
    for service in config["services"].values():
        used["networks"].update(service.get("networks", {"default": {}}))
        for volume in service.get("volumes", []):
            if volume.get("type") == "volume" and volume.get("source"):
                used["volumes"].add(volume["source"])
        for key in ("configs", "secrets"):
            for entry in service.get(key, []):
                used[key].add(entry if isinstance(entry, str) else entry["source"])
    return {
        **config,
        **{
            key: {name: value for name, value in config[key].items() if name in names}
            for key, names in used.items()
            if key in config
        },
    }


async def prepare(executor: ComposeExecutor) -> None:
    run = executor.run
    profile = TestExecutionProfile.model_validate(run.profile)
    legacy_budget = TestResourceBudget.from_environment()
    ticket = getattr(executor, "admission", None)
    budget = TestResourceBudget(
        memory=ticket["memory"] if ticket else legacy_budget.memory,
        cpus=legacy_budget.cpus,
        pids=legacy_budget.pids,
    )
    snapshot = executor.directory / "source"
    source = executor.directory.parent.parent / run.repository_name
    if not (executor.directory / "checkpoint.ready").is_file() and not (source / ".git").exists():
        async with redis_connection() as redis:
            async with wait_for_lock(
                redis,
                lock_key(run.task_id, "test-workspace"),
                ttl_seconds=WORKSPACE_LOCK_SECONDS,
                wait_seconds=WORKSPACE_WAIT_SECONDS,
            ) as acquired:
                if not acquired:
                    raise ConflictError("Подготовка рабочей копии занята другим прогоном")
                async with async_session_factory() as db:
                    task = await db.get(Task, run.task_id)
                    assert task is not None
                    await prepare_task_workspace(db, task=task, repos_root=resolve_repos_root())
    copying = asyncio.create_task(
        asyncio.to_thread(prepare_check_snapshot, source, executor.directory)
    )
    try:
        await asyncio.shield(copying)
    except asyncio.CancelledError:
        # Поток копирования должен закончить запись до удаления снимка.
        await copying
        raise
    if executor.resource_monitor is not None and run.profile.get("memory_history"):
        keys = await asyncio.to_thread(
            test_memory_history.configuration_keys, run.profile, snapshot, run.check
        )
        executor.resource_monitor.snapshot.memory_history = {
            **executor.resource_monitor.snapshot.memory_history,
            "keys": keys,
        }
    example = inside(snapshot, ".env.example")
    env_file = snapshot / ".env"
    variables = "\n".join(
        key + "='" + value.replace("'", "\\'") + "'" for key, value in profile.environment.items()
    )
    env_file.touch(mode=0o600)
    env_file.write_text((example.read_text() if example.is_file() else "") + "\n" + variables)

    if profile.runner_image:
        config = session_check_config(profile, snapshot)
    else:
        args = [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "--project-name",
            project_name(run.id),
        ]
        for filename in profile.compose_files:
            file = inside(snapshot, filename)
            if not file.is_file():
                raise ValidationError(f"Compose-файл {filename} отсутствует")
            args.extend(["--file", str(file)])
        args.extend(["config", "--format", "json"])
        # Разбор Compose читает env_file/include до нашей проверки. Выполняем
        # его в контейнере, которому доступен только снимок репозитория.
        args = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            f"--memory={min(COMPOSE_RENDER_MEMORY_BYTES, budget.memory)}",
            f"--memory-swap={min(COMPOSE_RENDER_MEMORY_BYTES, budget.memory)}",
            f"--cpus={min(float(COMPOSE_RENDER_CPUS), budget.cpus)}",
            "--label",
            f"tracker.test_run={run.id}",
            *await mount_args(snapshot, resolve_repos_root()),
            "-w",
            str(snapshot),
            COMPOSE_RENDER_IMAGE,
            *args,
        ]
        config = json.loads(await executor.command(args, capture=True))
    if profile.service not in config.get("services", {}):
        raise ValidationError("Сервис выполнения отсутствует в Compose")
    config = select_test_services(
        config,
        profile.service,
        start_dependencies=profile.start_dependencies.get(run.check, run.check != "lint"),
    )
    app_environment = config["services"][profile.service].setdefault("environment", {})
    validate_environment(profile, {**app_environment, **profile.environment})
    validate_storage(executor.directory, profile)
    validate_storage(resolve_user_files_root(), profile)
    await validate_docker_storage(docker_command, profile)
    pooled_roles: list[str] = []
    # Общий пул применяется только к внутреннему образу с известным контрактом DSN.
    # Compose репозитория всегда сохраняет собственные зависимости и подключения.
    if profile.shared_services and profile.runner_image and ticket:
        candidates = {
            key: value for key, value in config["services"].items() if key != profile.service
        }
        supported = {}
        for key, value in candidates.items():
            role = str(value.get("image", "")).rsplit("/", 1)[-1].split(":")[0].split("@")[0]
            accepted_images = {"postgres:16-alpine", "mysql:8.0", "redis:7", "redis:7-alpine"}
            if (
                role in test_service_pool.IMAGES
                and value.get("image") in accepted_images
                and not value.get("build")
                and (
                    profile.runner_image
                    or not value.get("command")
                    or (
                        role == "redis"
                        and value.get("command") == ["redis-server", "--appendonly", "yes"]
                    )
                )
                and not any(
                    "/docker-entrypoint-initdb.d" in str(v) for v in value.get("volumes", [])
                )
            ):
                supported[key] = role
        # Не подменяем неизвестные зависимости или версии молча.
        connection_keys = set(config["services"][profile.service].get("environment", {})) | set(
            profile.environment
        )
        custom_connection = bool(
            connection_keys & {"DATABASE_URL", "SQLALCHEMY_DATABASE_URI", "DB_URL"}
        )
        if candidates and len(supported) == len(candidates) and not custom_connection:
            pooled_roles = sorted(set(supported.values()))
            config["services"] = {profile.service: config["services"][profile.service]}
            config["services"][profile.service]["depends_on"] = {}
            config = prune_unused_resources(config)
        elif candidates:
            logger.info(
                "test_pool_fallback", run_id=str(run.id), reason="Несовместимый Compose или DSN"
            )
            # Не меняем семантику нестандартных СУБД/образов: отдельное окружение.
            run.profile = {
                **run.profile,
                "shared_services": False,
            }
            await update_run(run.id, profile=run.profile)
    if ticket:
        budget = TestResourceBudget(
            memory=test_admission.required_memory(run.profile, build=False),
            cpus=budget.cpus,
            pids=budget.pids,
        )
    explicit_memory = {}
    explicit_swap = {}
    for key, service in config["services"].items():
        configured = service.get("deploy", {}).get("resources", {}).get("limits", {})
        limits = [
            memory_bytes(v)
            for v in (service.get("mem_limit"), configured.get("memory"))
            if v is not None
        ]
        if limits:
            explicit_memory[key] = min(limits)
        combined = service.get("memswap_limit")
        if combined not in (None, 0, -1):
            explicit_swap[key] = memory_bytes(combined)
    config = await isolated_config(
        config,
        snapshot=snapshot,
        run_id=run.id,
        main_service=profile.service,
        budget=budget,
    )
    if profile.runner_image:
        config["services"][profile.service]["security_opt"] = ["no-new-privileges:true"]
    if profile.working_directory:
        config["services"][profile.service]["working_dir"] = profile.working_directory
    for service in config["services"].values():
        service["environment"] = {
            **service.get("environment", {}),
            **{
                key: value.replace("$", "$$")
                for key, value in run.profile.get("environment", {}).items()
            },
        }
    volume = await reporter_volume(
        executor.directory, resolve_repos_root(), volumes=config.setdefault("volumes", {})
    )
    app = config["services"][profile.service]
    if any(value.get("target") == "/opt/tracker-pytest" for value in app.get("volumes", [])):
        raise ValidationError("Путь /opt/tracker-pytest зарезервирован для диагностики")
    app.setdefault("volumes", []).append(volume)
    executor.pytest_reporter = True
    needs_build = any(service.get("build") for service in config["services"].values())
    if needs_build and not test_builder.enabled():
        await prepare_local_base_images(
            config,
            executor.directory,
            docker_command,
            executor.command,
        )
    manifest = executor.directory / "compose.json"
    manifest.touch(mode=0o600)
    # config уже интерполирован. Защищаем литералы $ при втором чтении Compose.
    manifest.write_text(json.dumps(config))
    if needs_build:
        await build_test_images(executor)
        if executor.resource_monitor is not None:
            executor.resource_monitor.set_phase("preparation")
        # run не поддерживает --no-build. Исключаем неявную сборку самим манифестом.
        for service in config["services"].values():
            if service.pop("build", None):
                service["pull_policy"] = "never"
        manifest.write_text(json.dumps(config))
    reserved_memory = None
    if pooled_roles:
        assert ticket is not None
        reserved_memory = await test_admission.reserve_pool(docker_command, run.id, pooled_roles)
        values = await test_service_pool.provision(
            docker_command,
            run.id,
            ticket["slot"],
            pooled_roles,
        )
        run.profile = {**run.profile, "environment": {**profile.environment, **values}}
        await update_run(run.id, profile=run.profile)
        network = project_name(run.id) + "-services"
        await test_service_pool.attach_network(docker_command, run.id, network, pooled_roles)
        config["networks"] = {"default": {"external": True, "name": network}}
        config["services"][profile.service]["networks"] = {"default": {}}

        config["services"][profile.service]["environment"].update(
            {
                key: value.replace("$", "$$")
                for key, value in run.profile.get("environment", {}).items()
            }
        )
    if ticket:
        available = (
            reserved_memory
            if reserved_memory is not None
            else await test_admission.runtime(docker_command, run.id, run.profile)
        )
        # Оценка используется только для допуска, память приложения не ограничивается.
        for key, service in config["services"].items():
            service.pop("mem_limit", None)
            service.pop("memswap_limit", None)
            service.get("deploy", {}).get("resources", {}).get("limits", {}).pop("memory", None)
            if key in explicit_memory:
                service["mem_limit"] = explicit_memory[key]
            if key in explicit_swap:
                service["memswap_limit"] = explicit_swap[key]
        limit_test_services(
            config["services"],
            TestResourceBudget(
                memory=available,
                cpus=budget.cpus,
                pids=budget.pids,
            ),
            main_service=profile.service,
        )
        manifest.write_text(json.dumps(config))
    dependencies = list(config["services"][profile.service].get("depends_on", {}))
    if dependencies:
        await executor.command(
            executor.compose(
                "up",
                "-d",
                "--wait",
                "--no-build",
                "--wait-timeout",
                str(DEPENDENCY_WAIT_SECONDS),
                *dependencies,
            )
        )


async def build_test_images(executor: ComposeExecutor) -> None:
    """Допуск сборки по памяти, без индивидуальной CPU/RAM-квоты BuildKit."""
    if executor.admission:
        await test_admission.build_limit(docker_command, executor.run.id)
    if executor.resource_monitor is not None:
        executor.resource_monitor.set_phase("build")
    name = project_name(executor.run.id)
    config = executor.directory / _BUILDER_CONFIG_NAME
    config.write_text(_BUILDER_CONFIG)
    try:
        if test_builder.enabled():
            await test_builder.ensure(docker_command, executor.run.id, executor.directory)
            manifest = executor.directory / "compose.json"
            build_config = json.loads(manifest.read_text())
            await prepare_local_base_images(
                build_config,
                executor.directory,
                docker_command,
                executor.command,
                builder=name,
            )
            manifest.write_text(json.dumps(build_config))
        else:
            await executor.command(
                [
                    "docker",
                    "buildx",
                    "create",
                    "--name",
                    name,
                    "--node",
                    name,
                    "--driver",
                    _BUILDER_DRIVER,
                    "--buildkitd-config",
                    str(config),
                    "--driver-opt",
                    "cpu-shares=1024",
                    "--driver-opt",
                    "default-load=true",
                    "--driver-opt",
                    "restart-policy=no",
                ]
            )
        with build_cache(run=executor.run, manifest=executor.directory / "compose.json") as cache:
            if executor.resource_monitor is not None:
                executor.resource_monitor.snapshot.memory_history = {
                    **executor.resource_monitor.snapshot.memory_history,
                    "cache": cache,
                }
            try:
                await executor.command(executor.compose("build", "--builder", name))
            except ComposeFailed as exc:
                exc.phase = "build"
                raise
    finally:
        # Не используем executor: отмена прогона не должна отменять очистку builder.
        pending_error = sys.exception()
        try:
            if executor.resource_monitor is not None:
                try:
                    resources = await executor.resource_monitor.capture(
                        failed=pending_error is not None
                    )
                    await update_run(
                        executor.run.id, resource_usage=resources.model_dump(mode="json")
                    )
                except Exception:
                    logger.warning("test_builder_metrics_failed", run_id=str(executor.run.id))
        finally:
            if pending_error is None and executor.resource_monitor is not None:
                executor.resource_monitor.set_phase("builder_cleanup")
            await remove_test_builder(executor.run.id, pending_error=pending_error)


class BuilderCleanupFailed(RuntimeError):
    """Сборка успешна, но удаление её сборщика не подтверждено."""


async def remove_test_builder(run_id: uuid.UUID, *, pending_error: BaseException | None) -> None:
    try:
        try:
            await docker_command("buildx", "rm", "--force", project_name(run_id))
        finally:
            if test_builder.enabled():
                await test_builder.cleanup(docker_command, run_id)
    except (RuntimeError, OSError, TimeoutError) as exc:
        if pending_error is None:
            raise BuilderCleanupFailed(
                f"Сборка завершена; не удалось удалить сборщик BuildKit: {exc}"
            ) from exc
        logger.warning("test_builder_cleanup_failed", run_id=str(run_id))


async def docker_command(*args: str) -> str:
    stdout, stderr, code = await capture_command(
        ["docker", *args],
        timeout=DOCKER_COMMAND_TIMEOUT_SECONDS,
        drain_timeout=LOG_DRAIN_TIMEOUT_SECONDS,
    )
    if code:
        raise RuntimeError(stderr.decode(errors="replace")[-2000:])
    output = stdout + stderr if args and args[0] == "logs" else stdout
    return output.decode(errors="replace").strip()


async def cleanup_run(
    run_id: uuid.UUID, *, include_agent: bool = True, reschedule_retries: bool = True
) -> None:
    with execution_lock(run_id) as owned:
        if not owned:
            return
        async with async_session_factory() as db:
            current = await db.get(TestRun, run_id)
        budget = (
            _finalization_seconds(current) if current is not None else FINALIZATION_TIMEOUT_SECONDS
        )
        try:
            async with asyncio.timeout(budget):
                await _locked_cleanup_run(
                    run_id, include_agent=include_agent, reschedule_retries=reschedule_retries
                )
        except TimeoutError:
            await update_run(
                run_id, cleanup_status="failed", cleanup_error="Превышен бюджет очистки"
            )
            raise


async def _locked_cleanup_run(
    run_id: uuid.UUID, *, include_agent: bool, reschedule_retries: bool
) -> None:
    async with redis_connection() as redis:
        try:
            async with acquire_task_operation_lock(
                redis,
                task_id=run_id,
                operation="test-cleanup",
                ttl_seconds=CLEANUP_LOCK_SECONDS,
            ):
                await _cleanup_run(
                    run_id, include_agent=include_agent, reschedule_retries=reschedule_retries
                )
        except LockNotAcquiredError:
            # Другой исполнитель уже очищает тот же прогон.
            return


async def _cleanup_run(
    run_id: uuid.UUID, *, include_agent: bool, reschedule_retries: bool = True
) -> None:
    async with async_session_factory() as db:
        run = await db.get(TestRun, run_id)
        if run is None:
            return
        task = await db.get(Task, run.task_id)
        assert task is not None
        directory = run_directory(task, run.id)
        if run.status in ACTIVE_STATUSES and run.termination_reason != "resource_wait":
            raise ConflictError("Сначала остановите выполняющийся прогон")
    result = _execution_result(run)
    reports_pending = bool(
        (
            result is not None
            and result.command_started
            and result.phase in {"diagnostics", "reports"}
        )
        or (run.cleanup_error and run.cleanup_error.startswith("Не удалось сохранить отчёты"))
    )
    await update_run(run_id, cleanup_status="running", cleanup_error=None)
    report_diagnostics: list[str] = []
    try:
        await test_admission.mark_cleanup(run_id)
        if reports_pending:
            reports = await save_reports(
                run, task, directory, container_expected=False, diagnostics=report_diagnostics
            )
            if report_diagnostics:
                await update_run(
                    run_id,
                    resource_usage={
                        **(run.resource_usage or {}),
                        "report_diagnostics": report_diagnostics,
                    },
                )
            await update_run(run_id, report_files=reports)
            reports_pending = False
        name = project_name(run_id)
        selector = f"label=com.docker.compose.project={name}"
        # Ресурсы ищутся по проекту даже при сбое до записи compose.json.
        containers = list(
            set(
                (await docker_command("ps", "-aq", "--filter", selector)).split()
                + (
                    await docker_command(
                        "ps",
                        "-aq",
                        "--filter",
                        f"label=tracker.test_run={run_id}",
                    )
                ).split()
            )
        )
        # Builder мог пережить аварийное завершение worker; имя содержит UUID прогона.
        containers += (
            await docker_command(
                "ps",
                "-aq",
                "--filter",
                f"name=^buildx_buildkit_{name}$",
            )
        ).split()
        if include_agent:
            containers += (
                await docker_command(
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=tracker.test_agent={run_id}",
                )
            ).split()
        if containers:
            logger.info(
                "test_containers_cleanup",
                run_id=str(run_id),
                task_id=str(run.task_id),
                include_agent=include_agent,
                status=run.status,
                containers=containers,
            )
            await docker_command("rm", "-f", "-v", *containers)
        networks = (await docker_command("network", "ls", "-q", "--filter", selector)).split()
        # Контейнеры приложения уже остановлены, новых записей в БД не будет.
        await test_service_pool.cleanup(docker_command, run_id)
        if networks:
            await docker_command("network", "rm", *networks)
        volumes = (await docker_command("volume", "ls", "-q", "--filter", selector)).split()
        volumes += (
            await docker_command(
                "volume",
                "ls",
                "-q",
                "--filter",
                f"name=^buildx_buildkit_{name}_state$",
            )
        ).split()
        if volumes:
            await docker_command("volume", "rm", *volumes)
        images = (
            await docker_command(
                "image",
                "ls",
                "--format",
                "{{.Repository}}:{{.Tag}}",
                "--filter",
                f"reference={name}-*",
            )
        ).split()
        if images:
            await docker_command("image", "rm", *images)
        if include_agent:
            async with redis_connection() as redis:
                await redis.delete(
                    gate_key(run_id), request_key(run_id), reservation_key(task.created_by, run_id)
                )
            agent_directory = resolve_sessions_root() / task.code / "test-agents" / str(run_id)
            if agent_directory.exists():
                await asyncio.to_thread(shutil.rmtree, agent_directory)
        if (
            await docker_command("ps", "-aq", "--filter", f"label=tracker.test_run={run_id}")
        ).strip():
            raise RuntimeError("Контейнеры предыдущей попытки ещё не удалены; повтор заблокирован")
        if directory.exists():
            if (can_retry(run) or run.termination_reason == "resource_wait") and (
                directory / "checkpoint.ready"
            ).is_file():
                for child in directory.iterdir():
                    if child.name in {"checkpoint", "checkpoint.ready"}:
                        continue
                    if child.is_dir() and not child.is_symlink():
                        await asyncio.to_thread(shutil.rmtree, child)
                    else:
                        child.unlink()
            else:
                await asyncio.to_thread(shutil.rmtree, directory)
        if include_agent or run.source != "ci-agent" or run.termination_reason == "resource_wait":
            await test_admission.release(run_id)
        cleanup_values = {
            "cleanup_status": "done" if include_agent or run.source != "ci-agent" else "pending",
            "profile": {**run.profile, "test_environment_cleaned": True},
        }
        await _complete_execution_result(
            run, restore_status=not report_diagnostics, cleanup_values=cleanup_values
        )
        if reschedule_retries and await schedule_infrastructure_retry(run_id):
            from tasks.test_runs import execute_test_run

            execute_test_run.apply_async(args=[str(run_id)], countdown=INFRA_RETRY_DELAY_SECONDS)
    except (RuntimeError, OSError, TimeoutError, ValidationError) as exc:
        await update_run(
            run_id,
            cleanup_status="failed",
            cleanup_error=(
                "Не удалось сохранить отчёты. Повторите очистку."
                if reports_pending
                else redact(str(exc), run.profile.get("environment", {}))
            ),
        )
        raise


async def save_reports(
    run: TestRun,
    task: Task,
    directory: Path,
    *,
    container_expected: bool = True,
    diagnostics: list[str] | None = None,
) -> list[str]:
    reports: list[str] = []
    prefix = report_directory(run)
    artifacts = task_artifacts_dir(task.code) / prefix
    for relative in run.profile.get("report_paths", []):
        source = inside(directory / "source", relative)
        destination = inside(artifacts, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not container_expected and destination.is_file():
            reports.append(f"{prefix}/{relative}")
            continue
        temporary = destination.with_name(".tracker-upload-report-" + uuid.uuid4().hex)
        try:
            await _copy_report(source=source, destination=temporary, run=run, relative=relative)
            if not temporary.is_file() or temporary.is_symlink():
                raise ValidationError("Отчёт должен быть обычным файлом")
            temporary.chmod(0o600)
            temporary.replace(destination)
        except RuntimeError as exc:
            message = str(exc).lower()
            if "could not find the file" in message:
                continue
            if not container_expected and (
                "no such object" in message or "no such container" in message
            ):
                if diagnostics is not None:
                    diagnostics.append(f"Отчёт {relative} недоступен: контейнер удалён")
                continue
            raise OSError(f"Не удалось выгрузить отчёт {relative}: {exc}") from exc
        finally:
            if temporary.is_dir() and not temporary.is_symlink():
                await capture_command(
                    [
                        sys.executable,
                        "-c",
                        "import shutil,sys; shutil.rmtree(sys.argv[1])",
                        str(temporary),
                    ],
                    timeout=LOG_DRAIN_TIMEOUT_SECONDS,
                    drain_timeout=LOG_DRAIN_TIMEOUT_SECONDS,
                )
            else:
                temporary.unlink(missing_ok=True)
        reports.append(f"{prefix}/{relative}")
    return reports


_REPORT_COPY_SCRIPT = """import os,shutil,sys
source=os.open(sys.argv[1], os.O_RDONLY|os.O_NOFOLLOW)
destination=os.open(sys.argv[2], os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
with os.fdopen(source,'rb') as reader, os.fdopen(destination,'wb') as writer:
    shutil.copyfileobj(reader,writer)
    writer.flush()
    os.fsync(writer.fileno())
"""


async def _copy_report(*, source: Path, destination: Path, run: TestRun, relative: str) -> None:
    if source.is_file():
        _, error, code = await capture_command(
            [sys.executable, "-c", _REPORT_COPY_SCRIPT, str(source), str(destination)],
            timeout=DOCKER_COMMAND_TIMEOUT_SECONDS,
            drain_timeout=LOG_DRAIN_TIMEOUT_SECONDS,
        )
        if code:
            raise OSError(
                "Не удалось скопировать отчёт: "
                + redact(error.decode(errors="replace")[-2000:], run.profile.get("environment", {}))
            )
    else:
        container = f"{project_name(run.id)}-run"
        workdir = await docker_command("inspect", "--format", "{{.Config.WorkingDir}}", container)
        await docker_command("cp", f"{container}:{workdir or '/'}/{relative}", str(destination))


async def schedule_infrastructure_retry(run_id: uuid.UUID) -> bool:
    async with async_session_factory() as db:
        run = await db.scalar(sa.select(TestRun).where(TestRun.id == run_id).with_for_update())
        if run is None or not can_retry(run):
            return False
        cleaned = run.cleanup_status == "done" or (
            run.source == "ci-agent"
            and run.cleanup_status == "pending"
            and run.profile.get("test_environment_cleaned")
            and not run.cleanup_error
        )
        if not cleaned:
            return False
        attempts = [
            *run.profile.get("infrastructure_attempts", []),
            {
                "attempt": len(run.profile.get("infrastructure_attempts", [])) + 1,
                "error": run.error,
                "exit_code": run.exit_code,
                "reason": run.termination_reason,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            },
        ]
        run.profile = {
            **run.profile,
            "infrastructure_attempts": attempts,
            "infrastructure_retry_pending": False,
        }
        run.status = "retrying"
        run.next_attempt_at = datetime.now(UTC) + timedelta(seconds=INFRA_RETRY_DELAY_SECONDS)
        run.heartbeat_at = datetime.now(UTC)
        run.finished_at = None
        run.error = (
            f"Повтор {len(attempts)} из {MAX_INFRA_RETRIES} через {INFRA_RETRY_DELAY_SECONDS} с "
            "после временного сбоя инфраструктуры"
        )
        await db.commit()
        return True


async def execute_run(run_id: uuid.UUID) -> None:
    owned = False
    while True:
        claimed = await _execute_attempt(run_id)
        if claimed is None:
            return
        if claimed:
            owned = True
        elif not owned:
            return
        if not await schedule_infrastructure_retry(run_id):
            async with async_session_factory() as db:
                current = await db.get(TestRun, run_id)
                if current is None or current.status not in ACTIVE_STATUSES:
                    return
                if current.status != "retrying":
                    # Другая доставка очереди могла забрать повтор. Ждём её итог,
                    # чтобы вызывающая нода не приняла running за провал проверки.
                    await asyncio.sleep(1)
                    continue
        while True:
            async with async_session_factory() as db:
                run = await db.get(TestRun, run_id)
                if run is None or run.status not in ACTIVE_STATUSES:
                    return
                if run.status != "retrying":
                    break
                remaining = (
                    (run.next_attempt_at - datetime.now(UTC)).total_seconds()
                    if run.next_attempt_at
                    else 0
                )
                if run.cancel_requested or remaining <= 0:
                    break
            await asyncio.sleep(min(remaining, 1))


async def _defer_for_resources(
    run: TestRun, reason: str | None, admission_details: dict[str, Any]
) -> bool:
    """Не возвращаем в очередь прогон, завершённый родительской SDK-сессией."""
    if getattr(run, "created_at", None):
        admission_details["queue_age_seconds"] = max(
            0, int((datetime.now(UTC) - run.created_at).total_seconds())
        )
    async with async_session_factory() as db:
        changed = await db.scalar(
            sa.update(TestRun)
            .where(TestRun.id == run.id, TestRun.status == run.status)
            .values(
                heartbeat_at=datetime.now(UTC),
                next_attempt_at=datetime.now(UTC)
                + timedelta(seconds=test_admission.RESOURCE_RETRY_SECONDS),
                status="queued" if run.status == "agent" else run.status,
                resource_usage={
                    **(run.resource_usage or {}),
                    "wait_reason": reason,
                    "admission": admission_details,
                    "memory_history": run.profile.get("memory_history", {}),
                },
            )
            .returning(TestRun.id)
        )
        await db.commit()
    return changed is not None


async def defer_for_predecessor(run_id: uuid.UUID, reason: str) -> bool:
    """
    Не затираем результат или свежие метрики конкурентного исполнителя.
    """
    async with async_session_factory() as db:
        identity = await db.scalar(
            sa.update(TestRun)
            .where(
                TestRun.id == run_id,
                TestRun.status == "queued",
                TestRun.cancel_requested.is_(False),
            )
            .values(
                resource_usage=sa.func.coalesce(TestRun.resource_usage, sa.cast({}, JSONB)).op(
                    "||"
                )(sa.cast({"wait_reason": reason}, JSONB))
            )
            .returning(TestRun.id)
        )
        await db.commit()
    return identity is not None


async def prepare_admission_profile(run: TestRun) -> None:
    """
    Единая оценка следующего шага до допуска агента или исполнителя.
    """
    if getattr(run, "repository_id", None):
        history = await test_memory_history.prepare(run)
        run.profile = {**run.profile, "memory_history": history}
        await update_run(run.id, profile=run.profile)


async def _execute_attempt(run_id: uuid.UUID) -> bool | None:
    with execution_lock(run_id) as owned:
        if not owned:
            return False
        async with async_session_factory() as db:
            run = await db.get(TestRun, run_id)
        if run is None:
            return False
        if run.status != "retrying" and run.execution_result and await _resume_finalization(run):
            return True
        if run.status not in {"queued", "agent", "retrying"}:
            return False
        if run.cancel_requested:
            return await _execute_owned_attempt(run_id)
        await prepare_admission_profile(run)
        admission_details: dict[str, Any] = {}
        ticket, reason = await test_admission.acquire(
            docker=docker_command,
            run_id=run_id,
            profile={**run.profile, "_check": run.check},
            build=not bool(run.profile.get("runner_image")),
            diagnostics=admission_details,
            queued_run=run,
            repository_id=run.repository_id,
        )
        if ticket is None:
            if admission_details.get("disk_pressure"):
                from services.disk_cleanup import request_cleanup_for_wait

                await request_cleanup_for_wait(admission_details)
                if admission_details.get("cache_cleanup", {}).get("status") == "cleaned":
                    refreshed: dict[str, Any] = {}
                    ticket, reason = await test_admission.acquire(
                        docker=docker_command,
                        run_id=run_id,
                        profile={**run.profile, "_check": run.check},
                        build=not bool(run.profile.get("runner_image")),
                        diagnostics=refreshed,
                        queued_run=run,
                        repository_id=run.repository_id,
                    )
                    refreshed["cache_cleanup"] = admission_details["cache_cleanup"]
                    admission_details = refreshed
                    if ticket is not None:
                        ticket["decision"]["cache_cleanup"] = admission_details["cache_cleanup"]
                        return await _execute_owned_attempt(run_id, admission=ticket)
            cleanup = admission_details.get("cache_cleanup")
            if cleanup:
                reason = f"{reason}. {cleanup['reason']}"
                estimate = cleanup.get("previous", cleanup)
                if "reclaimable_bytes" in estimate:
                    reason += (
                        f" (дефицит: {estimate.get('deficit_bytes', 0) / 1024**3:.2f} ГиБ; "
                        f"пригодный кеш: {estimate['reclaimable_bytes'] / 1024**3:.2f} ГиБ)"
                    )
            if not await _defer_for_resources(run, reason, admission_details):
                return False
            if reason != (run.resource_usage or {}).get("wait_reason"):
                logger.info(
                    "test_admission_deferred",
                    run_id=str(run_id),
                    reason=reason,
                    estimates=run.profile.get("memory_history", {}).get("estimates", {}),
                )
            return None
        return await _execute_owned_attempt(run_id, admission=ticket)


class AttemptSuperseded(RuntimeError):
    pass


def _execution_result(run: TestRun) -> ExecutionResult | None:
    if not run.execution_result:
        return None
    result = ExecutionResult.model_validate(run.execution_result)
    if result.attempt_started_at != run.started_at:
        raise AttemptSuperseded("Результат принадлежит другой попытке")
    return result


def _finalization_seconds(run: TestRun) -> int:
    value = run.profile.get("finalization_timeout_seconds", FINALIZATION_TIMEOUT_SECONDS)
    return (
        value
        if isinstance(value, int)
        and MIN_FINALIZATION_TIMEOUT_SECONDS <= value <= MAX_FINALIZATION_TIMEOUT_SECONDS
        else FINALIZATION_TIMEOUT_SECONDS
    )


async def _store_execution_result(
    run: TestRun,
    result: ExecutionResult,
    *,
    initial: bool = False,
    log_artifact: str | None = None,
    extra_values: dict[str, Any] | None = None,
) -> None:
    if result.status == "retrying":
        return
    statement = sa.update(TestRun).where(
        TestRun.id == run.id,
        TestRun.started_at == result.attempt_started_at,
    )
    if initial:
        statement = statement.where(
            TestRun.status.in_(EXECUTING_STATUSES),
            TestRun.execution_result.is_(None),
        )
    for attempt in range(RESULT_WRITE_ATTEMPTS):
        try:
            async with async_session_factory() as db:
                values: dict[str, Any] = {
                    **(extra_values or {}),
                    "execution_result": result.model_dump(mode="json"),
                }
                if log_artifact is not None:
                    values["log_artifact"] = log_artifact
                changed = await db.scalar(statement.values(**values).returning(TestRun.id))
                await db.commit()
            if changed is None:
                raise AttemptSuperseded("Попытка уже завершена или заменена")
            run.execution_result = result.model_dump(mode="json")
            return
        except (OperationalError, InterfaceError):
            if attempt == RESULT_WRITE_ATTEMPTS - 1:
                raise
            await asyncio.sleep(RESULT_WRITE_RETRY_DELAY_SECONDS * (2**attempt))


async def _fail_finalization(
    run: TestRun,
    result: ExecutionResult,
    message: str,
    *,
    reason: str,
    resources: RunResources | None = None,
) -> None:
    result.finalization_error = redact(message, run.profile.get("environment", {}))[
        :RESULT_ERROR_CHARS
    ]
    resource_values: dict[str, Any] = (
        {"resource_usage": resources.model_dump(mode="json")} if resources else {}
    )
    async with asyncio.timeout(DIAGNOSTICS_TIMEOUT_SECONDS):
        await _store_execution_result(run, result)
        await update_run(
            run.id,
            status="ci_error",
            exit_code=result.exit_code,
            error=result.finalization_error,
            termination_reason=reason,
            finished_at=datetime.now(UTC),
            cleanup_status="failed",
            cleanup_error=(
                "Не удалось сохранить отчёты. Повторите очистку."
                if result.phase == "reports"
                else "Служебное завершение не закончено. Повторите очистку."
            ),
            **resource_values,
        )
    from tasks.test_runs import cleanup_test_run

    try:
        cleanup_test_run.apply_async(args=[str(run.id)], countdown=INFRA_RETRY_DELAY_SECONDS)
    except Exception as exc:
        logger.warning(
            "test_cleanup_delivery_failed", run_id=str(run.id), error_type=type(exc).__name__
        )


async def _complete_execution_result(
    run: TestRun, *, restore_status: bool = True, cleanup_values: dict[str, Any] | None = None
) -> None:
    result = _execution_result(run)
    if result is None or result.phase == "done":
        if cleanup_values:
            await update_run(run.id, **cleanup_values)
        return
    result.phase = "done"
    result.deadline_at = None
    if restore_status:
        result.finalization_error = None
    values: dict[str, Any] = {}
    if restore_status and run.termination_reason in {
        "report_error",
        "finalization_error",
        "finalization_timeout",
    }:
        resources = RunResources.model_validate(run.resource_usage or {})
        status, reason, error = result.status, result.termination_reason, result.error
        if status not in {"passed", "cancelled", "timed_out"} and any(
            row.oom_killed for row in resources.containers
        ):
            status, reason, error = (
                "ci_error",
                "oom_killed",
                "Docker подтвердил нехватку памяти (OOM)",
            )
        resources.diagnosis = diagnose_result(
            status=status,
            phase="tests",
            exit_code=result.exit_code,
            termination_reason=reason,
            oom=reason == "oom_killed",
            command_started=result.command_started,
        )
        values = dict(
            status=status,
            exit_code=result.exit_code,
            error=error,
            termination_reason=reason,
            resource_usage=resources.model_dump(mode="json"),
        )
    await _store_execution_result(run, result, extra_values={**(cleanup_values or {}), **values})


async def _finish_attempt(
    *,
    executor: ComposeExecutor,
    task: Task,
    monitor: TestRunMonitor,
    pulse: asyncio.Task[None] | None,
    sampling_stopped: asyncio.Event,
    result: ExecutionResult,
    recovering: bool = False,
) -> None:
    run = executor.run
    run_id, directory = run.id, executor.directory
    status, exit_code, error = result.status, result.exit_code, result.error
    termination_reason, executing = result.termination_reason, result.command_started
    sampling_finished = (
        await stop_sampling(pulse, sampling_stopped, run_id=run_id) if pulse is not None else True
    )
    try:
        await test_admission.mark_cleanup(run_id)
    except OSError as exc:
        logger.warning(
            "test_admission_cleanup_mark_failed",
            run_id=str(run_id),
            error_type=type(exc).__name__,
        )
    try:
        if not sampling_finished:
            raise TimeoutError("Фоновый сбор метрик не остановлен вовремя")
        resources = await monitor.finish(failed=status != "passed")
    except Exception:
        logger.warning("test_metrics_finalization_failed", run_id=str(run_id))
        resources = monitor.final_snapshot(collection_error="Не удалось завершить сбор диагностики")
    if status not in {"passed", "cancelled", "timed_out"} and any(
        row.oom_killed for row in resources.containers
    ):
        termination_reason = "oom_killed"
        status = "ci_error"
        error = "Docker подтвердил нехватку памяти (OOM): " + ", ".join(
            row.service for row in resources.containers if row.oom_killed
        )
    application = next(
        (row for row in resources.containers if row.name == f"{project_name(run_id)}-run"),
        None,
    )
    command_started = (
        application.status in {"running", "exited", "removed"}
        if application
        else None
        if resources.collection_error
        else False
    )
    resources.diagnosis = diagnose_result(
        status=status,
        phase=resources.phase,
        exit_code=exit_code,
        termination_reason=termination_reason,
        oom=termination_reason == "oom_killed",
        command_started=command_started,
    )
    observation = resources.memory_observations.get("run")
    if observation:
        observation.complete = (
            status in {"passed", "failed"}
            and observation.samples >= 2
            and observation.errors == 0
            and not resources.collection_error
            and termination_reason != "oom_killed"
        )
    if termination_reason == "oom_killed":
        for observation in resources.memory_observations.values():
            observation.complete = False
            observation.oom = True
    result.phase = "reports"
    await _store_execution_result(run, result)
    try:
        report_diagnostics: list[str] = []
        reports = await save_reports(
            run,
            task,
            directory,
            container_expected=executing and not recovering,
            diagnostics=report_diagnostics,
        )
        if report_diagnostics and executing:
            resources.report_diagnostics = report_diagnostics
            raise OSError("\n".join(report_diagnostics))
    except (OSError, ValidationError, TimeoutError) as exc:
        resources.diagnosis = diagnose_result(
            status="ci_error",
            phase="reports",
            exit_code=exit_code,
            termination_reason="report_error",
            oom=False,
        )
        await _fail_finalization(run, result, str(exc), reason="report_error", resources=resources)
        return
    result.phase = "cleanup"
    await _store_execution_result(run, result)

    await update_run(
        run_id,
        status=status,
        exit_code=exit_code,
        error=redact(error, run.profile.get("environment", {})) if error else None,
        finished_at=datetime.now(UTC),
        report_files=reports,
        termination_reason=termination_reason,
        resource_usage=resources.model_dump(mode="json"),
        log_artifact=executor.log_artifact,
        profile={
            **run.profile,
            "infrastructure_retry_pending": (
                status == "ci_error"
                and termination_reason in TRANSIENT_REASONS
                and len(run.profile.get("infrastructure_attempts", [])) < MAX_INFRA_RETRIES
            ),
        },
    )
    with contextlib.suppress(RuntimeError, OSError, TimeoutError):
        await cleanup_run(run_id, include_agent=run.source != "ci-agent", reschedule_retries=False)


async def _finalize_attempt(
    *,
    executor: ComposeExecutor,
    task: Task,
    monitor: TestRunMonitor,
    pulse: asyncio.Task[None] | None,
    sampling_stopped: asyncio.Event,
    result: ExecutionResult,
    initial: bool = True,
) -> None:
    run = executor.run
    budget = _finalization_seconds(run)
    result.deadline_at = datetime.now(UTC) + timedelta(seconds=budget)
    try:
        async with asyncio.timeout(budget):
            await _store_execution_result(
                run, result, initial=initial, log_artifact=executor.log_artifact
            )
            await _finish_attempt(
                executor=executor,
                task=task,
                monitor=monitor,
                pulse=pulse,
                sampling_stopped=sampling_stopped,
                result=result,
                recovering=not initial,
            )
    except AttemptSuperseded:
        logger.warning("test_finalization_superseded", run_id=str(run.id))
    except Exception as exc:
        # Служебный сбой не должен уничтожить уже полученный результат команды.
        if pulse is not None and not pulse.done():
            await stop_sampling(pulse, sampling_stopped, run_id=run.id)
        reason = "finalization_timeout" if isinstance(exc, TimeoutError) else "finalization_error"
        try:
            await _fail_finalization(
                run,
                result,
                "Превышен общий бюджет завершения" if isinstance(exc, TimeoutError) else str(exc),
                reason=reason,
            )
        except Exception as failure:
            logger.error(
                "test_finalization_persistence_failed",
                run_id=str(run.id),
                error_type=type(failure).__name__,
            )
            raise
    finally:
        if pulse is not None and not pulse.done():
            await stop_sampling(pulse, sampling_stopped, run_id=run.id)


async def _resume_finalization(run: TestRun) -> bool:
    result = _execution_result(run)
    if result is None or result.phase == "done":
        return False
    async with async_session_factory() as db:
        task = await db.get(Task, run.task_id)
    if task is None:
        return False
    executor = ComposeExecutor(run, run_directory(task, run.id), task_code=task.code)
    monitor = TestRunMonitor(
        run.id, docker_command, lambda text: redact(text, run.profile.get("environment", {}))
    )
    snapshot = RunResources.model_validate(run.resource_usage or {})
    if snapshot.phases:
        monitor.restore_snapshot(snapshot)
    elif result.command_started:
        monitor.set_phase("tests")
    executor.resource_monitor = monitor
    executor.archive_created = bool(run.log_artifact)
    await _finalize_attempt(
        executor=executor,
        task=task,
        monitor=monitor,
        pulse=None,
        sampling_stopped=asyncio.Event(),
        result=result,
        initial=False,
    )
    return True


async def _execute_owned_attempt(
    run_id: uuid.UUID, *, admission: dict[str, Any] | None = None
) -> bool | None:
    async with async_session_factory() as db:
        claimed = await db.execute(
            sa.update(TestRun)
            .where(
                TestRun.id == run_id,
                TestRun.status.in_(("queued", "agent", "retrying")),
                sa.or_(
                    TestRun.cancel_requested,
                    TestRun.next_attempt_at.is_(None),
                    TestRun.next_attempt_at <= datetime.now(UTC),
                ),
            )
            .values(
                status="preparing",
                cleanup_status="pending",
                next_attempt_at=None,
                error=None,
                termination_reason=None,
                exit_code=None,
                execution_result=None,
                started_at=datetime.now(UTC),
                heartbeat_at=datetime.now(UTC),
            )
            .returning(TestRun)
        )
        run = claimed.scalar_one_or_none()
        await db.commit()
        if run is None:
            return False
        task = await db.get(Task, run.task_id)
        assert task is not None
        directory = run_directory(task, run.id)
    directory.mkdir(parents=True, exist_ok=True)
    if admission:
        async with test_admission.control_lock():
            tickets = test_service_pool.read_json(test_service_pool.root() / "tickets.json")
            if str(run_id) in tickets:
                tickets[str(run_id)]["directory"] = str(directory)
                if admission.get("decision", {}).get("cache_cleanup"):
                    tickets[str(run_id)]["decision"]["cache_cleanup"] = admission["decision"][
                        "cache_cleanup"
                    ]
                test_service_pool.write_json(test_service_pool.root() / "tickets.json", tickets)
    run.profile = {
        **run.profile,
        "test_environment_cleaned": False,
        "infrastructure_retry_pending": False,
    }
    await update_run(run_id, profile=run.profile)
    if run.profile.get("infrastructure_attempts"):
        header = (
            f"\n--- Повтор {len(run.profile['infrastructure_attempts'])} "
            "после временного сбоя инфраструктуры ---\n"
        )
        run.logs = (run.logs + header)[-MAX_LOG_BYTES:]
        with contextlib.closing(
            LogWriter(
                task.code, run.id, run.profile.get("environment", {}), attempt=attempt_number(run)
            )
        ) as writer:
            writer.write(header, final=True)
        await update_run(run_id, logs=run.logs)
    executor = ComposeExecutor(run, directory, task_code=task.code)
    executor.admission = admission

    monitor = TestRunMonitor(
        run_id,
        docker_command,
        lambda text: redact(text, run.profile.get("environment", {})),
        budget_bytes=admission.get("budget") if admission else None,
        parallel_limit=admission.get("parallel", 3) if admission else 3,
    )

    monitor.snapshot.memory_history = run.profile.get("memory_history", {})
    executor.resource_monitor = monitor

    sampling_stopped = asyncio.Event()

    async def heartbeat() -> None:
        while not sampling_stopped.is_set():
            snapshot = await monitor.sample()
            if sampling_stopped.is_set():
                return
            await update_run(
                run_id,
                only_active=True,
                heartbeat_at=datetime.now(UTC),
                resource_usage=snapshot.model_dump(mode="json"),
            )
            try:
                await asyncio.wait_for(sampling_stopped.wait(), SAMPLE_INTERVAL_SECONDS)
            except TimeoutError:
                pass

    pulse = asyncio.create_task(heartbeat())
    executing = False
    status, exit_code, error = "ci_error", None, None
    termination_reason = None
    timeout_stage = "preparation"
    try:
        profile = TestExecutionProfile.model_validate(run.profile)
        async with asyncio.timeout(profile.preparation_timeout_seconds or profile.timeout_seconds):
            if await cancelled(run_id):
                raise RunCancelled
            await prepare(executor)
        timeout_stage = "tests"
        async with asyncio.timeout(profile.timeout_seconds):
            await update_run(run_id, status="running")
            executing = True
            monitor.set_phase("tests")
            command = run.profile["commands"][run.check]
            if executor.pytest_reporter:
                command = reporter_command(command)
            await executor.command(
                executor.compose(
                    "run",
                    "--name",
                    f"{project_name(run_id)}-run",
                    "--no-deps",
                    "-T",
                    run.profile["service"],
                    "sh",
                    "-c",
                    command,
                )
            )
            status, exit_code = "passed", 0
    except test_admission.ResourceWait as exc:
        status = "retrying"
        error = str(exc)
        termination_reason = "resource_wait"
    except RunCancelled:
        status = "cancelled"
        termination_reason = "user_cancelled"
    except TimeoutError:
        status = "timed_out"
        error = (
            "Команда проверки превысила таймаут выполнения"
            if timeout_stage == "tests"
            else "Подготовка тестового окружения превысила таймаут"
        )
        termination_reason = "timeout"
    except ComposeFailed as exc:
        status = failed_run_status(
            executing=executing,
            exit_code=exc.exit_code,
            failure_exit_codes=run.profile.get("failure_exit_codes", {}).get(run.check),
        )
        exit_code = exc.exit_code
        transient = transient_infrastructure_error(exc, exit_code=exc.exit_code, phase=exc.phase)
        if transient and exc.phase == "build":
            test_build_preparation.postpone(run.repository_id)
        if exc.exit_code < 0 or exc.exit_code >= 128:
            termination_reason = (
                "signal"
                if exc.exit_code < 0
                else await container_exit_reason(run_id)
                if executing
                else "unknown_exit"
            )
        elif status == "ci_error":
            termination_reason = "infrastructure_unavailable" if transient else "executor_error"
        if termination_reason == "oom_killed":
            error = "Docker подтвердил остановку проверки из-за нехватки памяти (OOM)"
        elif not executing:
            error = str(exc)
        elif status == "failed":
            error = f"Проверки не прошли (код {exc.exit_code})"
        elif termination_reason == "signal":
            number = abs(exc.exit_code)
            error = f"Процесс проверки прерван сигналом {number}; источник сигнала неизвестен"
        elif status == "ci_error":
            error = f"Сбой запуска или выполнения проверки (код {exc.exit_code})"
        else:
            error = (
                f"Команда завершилась с кодом {exc.exit_code}; результат не определён. "
                "Укажите коды провала проверки в профиле репозитория."
            )
        from services.disk_monitor import disk_error_message

        disk_failure = disk_error_message(str(exc))
        if disk_failure and not executing:
            status, termination_reason, error = "ci_error", "disk_pressure", disk_failure
    except BuilderCleanupFailed as exc:
        error = str(exc)
        termination_reason = "builder_cleanup_error"
    except asyncio.CancelledError:
        termination_reason = "executor_cancelled"
        error = "Исполнитель проверки был прерван; результат не подтверждён"
        raise
    except Exception as exc:
        error = str(exc)
        termination_reason = (
            "infrastructure_unavailable"
            if transient_infrastructure_error(exc)
            else "executor_error"
        )
    finally:
        logger.info(
            "test_execution_finished",
            run_id=str(run_id),
            task_id=str(task.id),
            status=status,
            exit_code=exit_code,
            termination_reason=termination_reason,
        )
        pytest_summary = executor.pytest_failures.completed_summary
        result = ExecutionResult.model_validate(
            dict(
                attempt_started_at=run.started_at,
                completed_at=datetime.now(UTC),
                status=status,
                exit_code=exit_code,
                command_started=executing,
                pytest_summary=pytest_summary,
                termination_reason=termination_reason,
                error=redact(error, run.profile.get("environment", {}))[:RESULT_ERROR_CHARS]
                if error
                else None,
            )
        )
        await _finalize_attempt(
            executor=executor,
            task=task,
            monitor=monitor,
            pulse=pulse,
            sampling_stopped=sampling_stopped,
            result=result,
        )

    if termination_reason == "resource_wait":
        async with async_session_factory() as db:
            current = await db.get(TestRun, run_id)
        if (
            current is not None
            and current.profile.get("test_environment_cleaned")
            and not current.cleanup_error
        ):
            await update_run(
                run_id,
                status="queued",
                next_attempt_at=datetime.now(UTC)
                + timedelta(seconds=test_admission.RESOURCE_RETRY_SECONDS),
                finished_at=None,
                resource_usage={"wait_reason": error},
                error=None,
            )
            return None
        # Не публикуем временную нехватку ресурсов как провал проверки.
        # Терминальная ошибка нужна только если подтверждённая очистка не удалась.
        await update_run(
            run_id,
            status="ci_error",
            error="Не удалось очистить окружение перед повторным допуском",
        )
    return True


async def _warn_overdue_finalization(run_id: uuid.UUID) -> None:
    async with async_session_factory() as db:
        run = await db.get(TestRun, run_id)
    if run is None or not run.execution_result:
        return
    result = _execution_result(run)
    if result is None or result.phase == "done" or result.deadline_at is None:
        return
    if result.deadline_at > datetime.now(UTC):
        return
    async with redis_connection() as redis:
        first = await redis.set(
            f"test-finalization-overdue:{run_id}:{result.attempt_started_at.isoformat()}",
            "1",
            nx=True,
            ex=FINALIZATION_WARNING_TTL_SECONDS,
        )
    if first:
        logger.warning(
            "test_finalization_overdue",
            run_id=str(run_id),
            phase=result.phase,
            deadline_at=result.deadline_at.isoformat(),
        )


async def recover_lost_run(run_id: uuid.UUID, threshold: datetime) -> None:
    from tasks.test_runs import cleanup_test_run

    async with async_session_factory() as remote_db:
        if (
            await remote_db.scalar(sa.select(TestRun.provider).where(TestRun.id == run_id))
            == "gitlab"
        ):
            return
    with execution_lock(run_id) as owned:
        if not owned:
            await _warn_overdue_finalization(run_id)
            return
        from services.test_container_memory import container_memory
        from services.test_run_metrics import ExecutorResources

        async with async_session_factory() as db:
            row = (
                await db.execute(
                    sa.select(TestRun.resource_usage, TestRun.status, TestRun.heartbeat_at).where(
                        TestRun.id == run_id
                    )
                )
            ).one_or_none()
        if row is None or row.status not in EXECUTING_STATUSES:
            return
        async with async_session_factory() as db:
            current = await db.get(TestRun, run_id)
        if current is not None and current.execution_result:
            await _resume_finalization(current)
            return
        if row.heartbeat_at is not None and row.heartbeat_at >= threshold:
            return
        usage = dict(row.resource_usage or {})
        evidence = usage.get("executor")
        error = "Воркер прогона потерял связь"
        if evidence:
            try:
                worker = ExecutorResources.model_validate(evidence)
                async with asyncio.timeout(10):
                    readings = await container_memory(docker_command, [worker.container_id])
                worker.observe(readings[worker.container_id].oom_kills)
                usage["executor"] = worker.model_dump()
                if worker.oom_during_attempt:
                    error += "; во время попытки в контейнере исполнителя зарегистрирован OOM"
            except (RuntimeError, OSError, TimeoutError, ValueError, KeyError):
                pass  # Без доказательства сохраняем worker_lost, а не утверждаем OOM.
        async with async_session_factory() as db:
            changed = await db.execute(
                sa.update(TestRun)
                .where(
                    TestRun.id == run_id,
                    TestRun.status.in_(EXECUTING_STATUSES),
                    sa.or_(TestRun.heartbeat_at < threshold, TestRun.heartbeat_at.is_(None)),
                )
                .values(
                    status="ci_error",
                    error=error,
                    resource_usage=usage,
                    termination_reason="worker_lost",
                    finished_at=datetime.now(UTC),
                )
                .returning(TestRun.id)
            )
            stale = changed.scalar_one_or_none()
            await db.commit()
        if stale is not None:
            cleanup_test_run.delay(str(run_id))


async def recover_stale_runs() -> None:
    """Лёгкий проход: без полного обхода Docker и завершённых прогонов."""
    from services.gitlab_test_runs import recover_remote_runs

    await recover_remote_runs()
    threshold = datetime.now(UTC) - timedelta(seconds=STALE_SECONDS)
    cursor: uuid.UUID | None = None
    # Ограничены размер пачки и объём одного прохода; следующий проход
    # снова выберет оставшиеся устаревшие записи.
    for _ in range(RECOVERY_MAX_BATCHES):
        async with async_session_factory() as db:
            query = sa.select(TestRun.id).where(
                TestRun.provider == "tracker",
                TestRun.status.in_(EXECUTING_STATUSES),
                sa.or_(
                    TestRun.execution_result.is_not(None),
                    TestRun.heartbeat_at < threshold,
                    TestRun.heartbeat_at.is_(None),
                ),
            )
            if cursor is not None:
                query = query.where(TestRun.id > cursor)
            runs = list(
                (await db.scalars(query.order_by(TestRun.id).limit(RECOVERY_BATCH_SIZE))).all()
            )
        for run_id in runs:
            await recover_lost_run(run_id, threshold)
        if len(runs) < RECOVERY_BATCH_SIZE:
            break
        cursor = runs[-1]


async def recover_runs() -> None:
    """
    Повторная доставка очереди и уборка прогонов, переживших свой воркер.
    """
    from tasks.test_runs import cleanup_test_run, execute_test_run

    threshold = datetime.now(UTC) - timedelta(seconds=STALE_SECONDS)
    async with async_session_factory() as db:
        runs = list(
            (
                await db.scalars(
                    sa.select(TestRun).where(
                        TestRun.provider == "tracker",
                        sa.or_(
                            TestRun.status.in_(ACTIVE_STATUSES),
                            TestRun.cleanup_status.in_(("pending", "failed", "running")),
                            TestRun.profile["infrastructure_retry_pending"].as_boolean().is_(True),
                        ),
                    )
                )
            ).all()
        )
    # Проверяем также ресурсы завершённых прогонов: запрос Docker мог
    # завершиться на демоне уже после аварийного выхода клиента.
    resources: set[uuid.UUID] = set()
    for kind, listing in (
        ("container", ["ps", "-aq"]),
        ("network", ["network", "ls", "-q"]),
        ("volume", ["volume", "ls", "-q"]),
    ):
        identifiers = (
            await docker_command(
                *listing,
                "--filter",
                "label=tracker.test_run",
            )
        ).split()
        if kind == "container":
            identifiers += (
                await docker_command(
                    *listing,
                    "--filter",
                    "label=tracker.test_agent",
                )
            ).split()
        if not identifiers:
            continue
        details = []
        for identifier in set(identifiers):
            try:
                details.extend(
                    json.loads(await docker_command("inspect", "--type", kind, identifier))
                )
            except RuntimeError:
                # Ресурс мог удалить параллельный исполнитель очистки.
                continue
        for item in details:
            labels = item.get("Config", {}).get("Labels") or item.get("Labels") or {}
            value = labels.get("tracker.test_run") or labels.get("tracker.test_agent", "")
            with contextlib.suppress(ValueError):
                resources.add(uuid.UUID(value))
    images = await docker_command(
        "image",
        "ls",
        "--format",
        "{{.Repository}}",
        "--filter",
        "reference=tracker-check-*",
    )
    for image in images.split():
        with contextlib.suppress(ValueError):
            resources.add(uuid.UUID(image.removeprefix("tracker-check-")[:32]))
    known = {run.id for run in runs}
    if resources - known:
        async with async_session_factory() as db:
            runs += list(
                (
                    await db.scalars(
                        sa.select(TestRun).where(
                            TestRun.id.in_(resources - known),
                            TestRun.cleanup_status == "done",
                        )
                    )
                ).all()
            )
    for run in runs:
        if run.status == "queued":
            if run.termination_reason == "resource_wait" and run.cleanup_status != "done":
                cleanup_test_run.delay(str(run.id))
            else:
                execute_test_run.delay(str(run.id))
        elif run.status == "retrying":
            if run.cancel_requested or (
                (run.next_attempt_at is None or run.next_attempt_at <= datetime.now(UTC))
                and (run.heartbeat_at is None or run.heartbeat_at < threshold)
            ):
                execute_test_run.delay(str(run.id))
        elif run.status == "awaiting_limit":
            if (
                run.cancel_requested
                or run.next_attempt_at is None
                or run.next_attempt_at <= datetime.now(UTC)
            ):
                execute_test_run.delay(str(run.id))
        elif run.status in ACTIVE_STATUSES:
            if run.heartbeat_at is not None and run.heartbeat_at >= threshold:
                continue
            await recover_lost_run(run.id, threshold)
        elif run.profile.get("infrastructure_retry_pending") and run.cleanup_status == "done":
            if await schedule_infrastructure_retry(run.id):
                execute_test_run.apply_async(
                    args=[str(run.id)], countdown=INFRA_RETRY_DELAY_SECONDS
                )
            else:
                await update_run(
                    run.id, profile={**run.profile, "infrastructure_retry_pending": False}
                )
        elif run.cleanup_status != "done" or run.id in resources:
            if (
                run.source == "ci-agent"
                and run.heartbeat_at is not None
                and run.heartbeat_at >= threshold
            ):
                continue
            cleanup_test_run.delay(str(run.id))


async def cancel_task_runs(db: AsyncSession, task_id: uuid.UUID) -> None:
    from services.test_dispatch import dispatch_test

    # Локальная ошибка ещё может ожидать очистку или переключение исполнителя.
    # Отмена запрещает продолжение, сохраняя исходный результат проверки.
    changed = await db.execute(
        sa.update(TestRun)
        .where(
            TestRun.task_id == task_id,
            sa.or_(
                TestRun.status.in_(ACTIVE_STATUSES),
                sa.and_(
                    TestRun.provider == "tracker",
                    TestRun.status.in_(LOCAL_FAILURE_STATUSES),
                ),
            ),
        )
        .values(cancel_requested=True)
        .returning(TestRun)
        .options(load_only(TestRun.id, TestRun.provider, TestRun.status))
    )
    waiting = [
        run
        for run in changed.scalars()
        if run.provider == "gitlab" or run.status == "awaiting_limit"
    ]
    await db.commit()
    for run in waiting:
        dispatch_test(run)


async def execute_node_check(
    *,
    db: AsyncSession,
    node: Node,
    node_log_id: uuid.UUID,
) -> tuple[bool, str, int | None, str | None]:
    from services.gitlab_test_runs import create_gitlab_run
    from services.test_dispatch import dispatch_test

    if node.test_repository_id is None or node.test_check is None:
        raise ValidationError("Для проверки выберите репозиторий и команду")
    log = await db.get(NodeLog, node_log_id)
    if log is None:
        raise NotFoundError("Запись выполнения ноды не найдена")
    task = await db.get(Task, log.task_id)
    assert task is not None
    run = await create_gitlab_run(
        db=db,
        task=task,
        repository_id=node.test_repository_id,
        check=node.test_check,
        source="node",
        idempotency_key=node_log_id,
    )
    dispatch_test(run)
    try:
        while True:
            async with async_session_factory() as read_db:
                current = await read_db.get(TestRun, run.id)
            assert current is not None
            if current.status not in ACTIVE_STATUSES and current.cleanup_status in (
                "done",
                "failed",
            ):
                from services.test_executor_fallback import fallback_to_gitlab, reverse_target

                if reverse_target(current):
                    await fallback_to_gitlab(current.id)
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                success = current.status == "passed" and current.cleanup_status == "done"
                notice = (current.remote or {}).get("fallback_reason")
                direction = (
                    "локально → GitLab TEST_ONLY"
                    if current.provider == "gitlab"
                    else "GitLab → локально"
                )
                prefix = (
                    f"Переключение {direction}"
                    if (current.remote or {}).get("executor_switches")
                    else "Полный локальный прогон"
                )
                output = (
                    f"{prefix}. Причина: {notice}\n\n{current.logs}" if notice else current.logs
                )
                if warning := (current.remote or {}).get("fallback_warning"):
                    output += f"\n\n{warning}"
                return (
                    success,
                    output,
                    current.exit_code,
                    current.error or current.cleanup_error,
                )
            await asyncio.sleep(POLL_SECONDS)
    except asyncio.CancelledError:
        await update_run(run.id, cancel_requested=True)
        raise
