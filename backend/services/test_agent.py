"""
Встроенные инструменты проверок и отдельные CI-агенты.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from claude_agent_sdk import RateLimitInfo
from claude_agent_sdk.types import (
    McpSdkServerConfig,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from clients.agent_session import AgentSession
from clients.agent_types import TurnPayload
from clients.claude_agent import TrackerSdkClient, build_claude_agent_options
from clients.cliproxy import open_cliproxy_client
from clients.host_tools import create_sdk_mcp_server, tool
from db.models.enums import LlmAccountStatus, NodeLogStatus, ReasoningEffort
from db.models.llm import LlmAccount
from db.models.logs import NodeLog
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from db.models.users import User
from db.session import async_session_factory
from prompts.catalog import prompt_text
from services import test_admission
from services.account_router import (
    ROUTE_LOCK_KEY,
    ROUTE_LOCK_TTL_SECONDS,
    ROUTE_LOCK_WAIT_SECONDS,
)
from services.agent_prompts import load_prompt_texts
from services.ci_log_files import redact
from services.ci_settings import ci_account_models
from services.ci_turn_gate import (
    CI_GATE_POLL_SECONDS,
    CI_KEY_TTL_SECONDS,
    gate_key,
    request_key,
    reservation_key,
    reservations,
)
from services.claude_config import session_config_dir
from services.distributed_lock import wait_for_lock
from services.errors import AppError, ConflictError, NotFoundError, ValidationError
from services.gitlab_test_logs import remote_log_page
from services.gitlab_test_runs import create_gitlab_run
from services.llm_account_checks import require_login
from services.llm_account_choice import (
    AccountView,
    ChoiceRequest,
    LimitWait,
    NoLlmAccountAvailableError,
    choose_account,
)
from services.llm_accounts import mark_account_rate_limited
from services.llm_providers import get_provider, provider_effort
from services.llm_routing import TurnRoute, llm_session_token, publish_route
from services.llm_usage import refresh_account_usage
from services.local_full_checks import available_local_checks
from services.redis_connection import redis_connection
from services.session_container import build_session_cli_env
from services.session_test_environment import (
    EnvironmentError as TestEnvironmentError,
)
from services.session_test_environment_worker import (
    ENVIRONMENT_LOCK_TTL_SECONDS,
    environment_lock_key,
    run_environment_operation,
)
from services.system_settings import get_llm_week_threshold
from services.task_artifacts import task_artifacts_dir
from services.task_workspace import task_repos_path
from services.test_command_checks import (
    CommandCheckRequest,
    create_command_run,
    create_profile_check,
)
from services.test_dispatch import dispatch_test
from services.test_executor_fallback import fallback_to_gitlab, reverse_target
from services.test_profile_types import TestExecutionProfile, TestProfile
from services.test_resources import TestResourceBudget
from services.test_run_lock import execution_lock
from services.test_run_output import (
    MCP_RESPONSE_BYTES,
    SUMMARY_BYTES,
    clip,
    compact_result,
    log_page,
)
from services.test_run_recovery import INFRA_RETRY_DELAY_SECONDS, MAX_INFRA_RETRIES
from services.test_runs import (
    ACTIVE_STATUSES,
    CI_LIMIT_RECHECK_SECONDS,
    CI_RETRY_MIN_SECONDS,
    cancelled,
    cleanup_run,
    docker_command,
    execute_run,
    prepare_admission_profile,
    update_run,
)

logger = get_logger("test_agent")

CI_AGENT_ERROR_BYTES = 1024
CI_AGENT_MEMORY_LIMIT = test_admission.AGENT_STARTUP_MEMORY
CI_AGENT_BUDGET_DIVISOR = 2
CI_AGENT_MAX_TURNS = 4
CI_AGENT_HEARTBEAT_SECONDS = 5
CI_AGENT_SHUTDOWN_TIMEOUT_SECONDS = 120
CI_CHECKS = ("unit", "integration")
SESSION_CLI_PATH = Path(__file__).resolve().parents[1] / "session_cli.py"


def response(payload: Any, *, error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text.encode("utf-8")) > MCP_RESPONSE_BYTES:
        error = True
        text = json.dumps(
            {"error": "Ответ превышает лимит; запросите меньшую порцию данных"}, ensure_ascii=False
        )
    return {
        "is_error": error,
        "content": [{"type": "text", "text": text}],
    }


def _profile_summary(repository: Repository) -> dict[str, Any]:
    profile = TestProfile.model_validate(repository.test_profile or {})
    gitlab = profile.gitlab
    if profile.full_runner == "local" or (not gitlab and profile.full_runner == "auto"):
        full_checks = available_local_checks(profile)
    else:
        full_checks = [
            check
            for check in ("unit_lint", "integration")
            if gitlab and (gitlab.jobs.names(check) or gitlab.test_only_jobs.names(check))
        ]
    return {
        "repository_id": repository.id,
        "name": repository.name,
        "checks": list(profile.commands),
        "full_runner": profile.full_runner,
        "full_checks": full_checks,
        "full_runner_error": None
        if full_checks
        else "Не настроен GitLab-профиль или команды полного локального прогона.",
        "environment": "repository_profile"
        if repository.test_profile is not None
        else "tracker_session",
        "working_directory": profile.working_directory
        or (None if repository.test_profile is not None else "/workspace/repository"),
    }


async def build_test_tools(task: Task) -> McpSdkServerConfig:
    task_id = task.id

    async def handle(name: str, args: dict[str, Any]) -> dict[str, Any]:

        try:
            async with async_session_factory() as db:
                current = await db.get(Task, task_id)
                if current is None:
                    raise NotFoundError("Задача не найдена")
                if name in ("prepare_environment", "cleanup_environment"):
                    async with (
                        redis_connection() as redis,
                        wait_for_lock(
                            redis,
                            environment_lock_key(task_id),
                            ttl_seconds=ENVIRONMENT_LOCK_TTL_SECONDS,
                            wait_seconds=0,
                        ) as locked,
                    ):
                        if not locked:
                            raise ConflictError(
                                "Подготовка или очистка тестового окружения уже идёт"
                            )
                        if name == "prepare_environment":
                            payload = await run_environment_operation(task_id, args["services"])
                            return response(payload)
                        return response(await run_environment_operation(task_id))
                if name == "profiles":
                    repositories = list(
                        (
                            await db.scalars(
                                sa.select(Repository)
                                .join(
                                    TaskRepository,
                                    TaskRepository.repository_id == Repository.id,
                                )
                                .where(TaskRepository.task_id == task_id)
                            )
                        ).all()
                    )
                    return response([_profile_summary(repository) for repository in repositories])
                if name == "run_command":
                    request = CommandCheckRequest.model_validate(args)
                    run = await create_command_run(db, task=current, request=request)
                    dispatch_test(run)
                    return response(compact_result(run))
                if name in ("run_check", "run_ci"):
                    repository_id = uuid.UUID(args["repository_id"])
                    key = uuid.UUID(args["idempotency_key"])
                    if name == "run_ci":
                        return response(
                            await create_ci_runs(
                                db,
                                task=current,
                                repository_id=repository_id,
                                key=key,
                            )
                        )
                    scope = args.get("scope", "full")
                    if scope not in {"targeted", "full"}:
                        raise ValidationError("Область проверки: targeted или full")
                    create = create_gitlab_run if scope == "full" else create_profile_check
                    run = await create(
                        db=db,
                        task=current,
                        repository_id=repository_id,
                        check=args["check"],
                        source="agent",
                        idempotency_key=key,
                    )
                    dispatch_test(run)
                else:
                    found = await db.get(TestRun, uuid.UUID(args["run_id"]))
                    if found is None:
                        raise NotFoundError("Прогон не найден")
                    run = found
                    if run.task_id != task_id:
                        raise NotFoundError("Прогон не найден")
                    if name == "get_check_result":
                        if reverse_target(run):
                            await db.commit()
                            await fallback_to_gitlab(run.id)
                            await db.refresh(run)
                            if reverse_target(run):
                                # Очередь уже владеет переходом: не выдаём промежуточный
                                # локальный сбой за окончательный результат проверки.
                                return response({**compact_result(run), "status": "retrying"})
                    if name == "read_check_log":
                        if run.provider == "gitlab":
                            return response(
                                await remote_log_page(
                                    db,
                                    run,
                                    offset=args["offset"],
                                    limit=args["limit"],
                                    version=args["version"],
                                )
                            )
                        return response(
                            await asyncio.to_thread(
                                log_page,
                                run,
                                offset=args["offset"],
                                limit=args["limit"],
                                version=args["version"],
                                task_code=current.code,
                            )
                        )
                    if name == "stop_check" and run.status in ACTIVE_STATUSES:
                        run.cancel_requested = True
                        await db.commit()
                        if run.provider == "gitlab":
                            dispatch_test(run)
                return response(compact_result(run))
        except (AppError, ValueError, KeyError, TestEnvironmentError) as exc:
            return response(str(exc), error=True)

    definitions: list[tuple[str, str, dict[str, Any]]] = [
        (
            "profiles",
            "Репозитории задачи: checks — точечные команды, full_checks — полные наборы. "
            "Пустые checks не означают отсутствия тестов; full_runner_error объясняет, "
            "какой настройки не хватает для полного прогона.",
            {},
        ),
        (
            "prepare_environment",
            "Prepare disposable task-local test services for direct commands. "
            "services is a comma-separated subset of mysql,postgres,redis. "
            "Returns test-only connection variables. Call again in each new session container. "
            "No production access, host ports, or Docker socket is provided.",
            {"services": str},
        ),
        (
            "cleanup_environment",
            "Remove this task's disposable test databases and network after direct checks. "
            "This deletes only ephemeral test data; do not call while checks are running.",
            {},
        ),
        (
            "run_check",
            "scope=full: полный набор; auto использует GitLab и локальный резерв "
            "при отсутствии TEST_ONLY. Для GitLab нужен опубликованный HEAD; "
            "существующие проверки переиспользуются. Для точечных тестов используй run_command. "
            "scope=targeted: локальная проверка. По умолчанию scope=full. "
            "При fallback_reason сообщи пользователю направление, причину переключения "
            "и фактически выполненный набор. fallback_warning объясняет отказ переключения. "
            "Передай UUID idempotency_key.",
            {
                "type": "object",
                "properties": {
                    "repository_id": {"type": "string"},
                    "check": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "scope": {"type": "string", "enum": ["full", "targeted"], "default": "full"},
                },
                "required": ["repository_id", "check", "idempotency_key"],
                "additionalProperties": False,
            },
        ),
        (
            "run_command",
            "Запустить точечную команду репозитория как прогон во вкладке тестов. "
            "Например: tracker-prepare-python && .venv/bin/pytest tests/test_feature.py. "
            "Сначала вызови profiles. С профилем используется его образ и окружение; "
            "Общий образ Tracker не подтверждает совпадение версий инструментов с CI. "
            "Если нужна проверка именно штатного CI, используй full_checks. "
            "start_dependencies=true включает его зависимости. Без профиля команда выполняется "
            "в /workspace/repository стандартного образа Tracker: services выбирает только "
            "нужные mysql, postgres, redis, доступны те же тестовые переменные, что у "
            "prepare_environment. В стандартном образе зависимости Python устанавливай "
            "из lock-файла через "
            "tracker-prepare-python в той же команде. Не передавай секреты в тексте команды. "
            "Новый UUID idempotency_key для новой операции; при повторе запроса сохрани параметры. "
            "retry=true задавай только для явно запрошенного повторного выполнения проверки. "
            "Дождись get_check_result и cleanup_status=done. Для резервного GitLab запуска "
            "явно укажи gitlab_profile=unit_lint или integration; это расширяет проверку "
            "до полного набора только при подтверждённом отсутствии инструмента. "
            "Всегда сообщай пользователю fallback_reason и fallback_warning.",
            CommandCheckRequest.model_json_schema(),
        ),
        (
            "run_ci",
            "Полный прогон unit+lint и integration. В auto использует GitLab или локальный "
            "резерв при отсутствии TEST_ONLY. Для GitLab нужен опубликованный HEAD. "
            "Возвращает ID прогонов. Дождись их результатов и cleanup_status=done.",
            {"repository_id": str, "idempotency_key": str},
        ),
        (
            "get_check_result",
            "Результат, сводка, фрагменты лога и состояние очистки.",
            {"run_id": str},
        ),
        (
            "read_check_log",
            "Чтение сохранённого лога порциями UTF-8. offset=0, limit=8192, "
            "version=пустая строка для первой порции; далее передавай next_offset и version.",
            {"run_id": str, "offset": str, "limit": str, "version": str},
        ),
        ("stop_check", "Остановить проверку и очистить окружение.", {"run_id": str}),
    ]
    tools = []
    for name, description, schema in definitions:

        async def handler(args: dict[str, Any], method: str = name) -> dict[str, Any]:
            return await handle(method, args)

        tools.append(tool(name, description, schema)(handler))
    return create_sdk_mcp_server(name="tracker-tests", tools=tools)


class CiLimitWaitError(Exception):
    """
    Подходящие аккаунты достигли порога; сессия ещё не началась.
    """

    def __init__(self, until: datetime) -> None:
        self.until = until
        super().__init__("CI-агент ожидает освобождения лимита")


async def ci_agent_route(owner_id: uuid.UUID, *, run_id: uuid.UUID | None = None) -> TurnRoute:
    async with async_session_factory() as db, open_cliproxy_client() as proxy:
        owner = await db.get(User, owner_id)
        if owner is None:
            raise NotFoundError("Автор задачи не найден")
        accounts = list(
            (
                await db.scalars(
                    sa.select(LlmAccount)
                    .where(
                        LlmAccount.created_by == owner_id,
                        LlmAccount.provider == owner.ci_agent_provider,
                        LlmAccount.status.in_(
                            (LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED)
                        ),
                    )
                    .order_by(LlmAccount.switch_order, LlmAccount.id)
                )
            ).all()
        )
        credentials = await proxy.list_credentials()
        week_threshold = await get_llm_week_threshold(db)
        for account in accounts:
            credential = next(
                (item for item in credentials if item.name == account.cliproxy_credential),
                None,
            )
            if credential is not None:
                await refresh_account_usage(
                    cliproxy=proxy,
                    account=account,
                    db_session=db,
                    auth_index=credential.auth_index,
                    now=datetime.now(UTC),
                )
                await db.commit()
        eligible = [
            account
            for account in accounts
            if any(item.name == account.cliproxy_credential for item in credentials)
            and owner.ci_agent_model in await ci_account_models(proxy, account)
        ]
        credentials_by_id = {account.id: account.cliproxy_credential for account in eligible}
        settings = (owner.ci_agent_provider, owner.ci_agent_model, owner.ci_agent_effort)
        async with redis_connection() as redis:
            async with wait_for_lock(
                redis,
                ROUTE_LOCK_KEY.format(user_id=owner_id),
                ttl_seconds=ROUTE_LOCK_TTL_SECONDS,
                wait_seconds=ROUTE_LOCK_WAIT_SECONDS,
            ) as acquired:
                if not acquired:
                    raise CiLimitWaitError(
                        datetime.now(UTC) + timedelta(seconds=CI_RETRY_MIN_SECONDS)
                    )
                await db.refresh(owner)
                if settings != (
                    owner.ci_agent_provider,
                    owner.ci_agent_model,
                    owner.ci_agent_effort,
                ):
                    raise CiLimitWaitError(
                        datetime.now(UTC) + timedelta(seconds=CI_RETRY_MIN_SECONDS)
                    )
                # Сеть уже опрошена. Под блокировкой читаем актуальные состояния и резервы.
                accounts = list(
                    (
                        await db.scalars(
                            sa.select(LlmAccount)
                            .where(
                                LlmAccount.id.in_([account.id for account in eligible]),
                                LlmAccount.created_by == owner_id,
                                LlmAccount.provider == owner.ci_agent_provider,
                            )
                            .order_by(LlmAccount.switch_order, LlmAccount.id)
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                accounts = [
                    account
                    for account in accounts
                    if account.cliproxy_credential == credentials_by_id.get(account.id)
                ]
                ci_turns = await reservations(redis, owner_id, exclude=run_id)
                running = dict(
                    (
                        await db.execute(
                            sa.select(
                                NodeLog.llm_account_id,
                                sa.func.count(NodeLog.id),
                            )
                            .where(
                                NodeLog.status == NodeLogStatus.RUNNING,
                                NodeLog.llm_account_id.in_([account.id for account in accounts]),
                            )
                            .group_by(NodeLog.llm_account_id)
                        )
                    ).all()
                )
                views = [
                    AccountView(
                        account,
                        tasks=running.get(account.id, 0) + ci_turns.get(account.id, 0),
                        running_turns=running.get(account.id, 0) + ci_turns.get(account.id, 0),
                        model_override=owner.ci_agent_model,
                    )
                    for account in accounts
                ]
                try:
                    choice = choose_account(
                        views,
                        ChoiceRequest(
                            now=datetime.now(UTC),
                            threshold_pct=owner.llm_switch_threshold_5h_pct,
                            week_threshold_pct=week_threshold,
                            current_id=None,
                            start_id=None,
                            tasks_in_work=1 + sum(view.tasks for view in views),
                        ),
                    )
                except NoLlmAccountAvailableError:
                    choice = None
                if isinstance(choice, LimitWait):
                    raise CiLimitWaitError(choice.until)
                if choice is not None:
                    account = choice.account
                    if run_id is not None and choice.opens_window:
                        account.window_started_at = datetime.now(UTC)
                        await db.commit()
                    if run_id is not None:
                        await redis.set(
                            reservation_key(owner_id, run_id),
                            str(account.id),
                            ex=CI_KEY_TTL_SECONDS,
                        )
                    return TurnRoute(
                        account_id=account.id,
                        prefix=account.cliproxy_prefix,
                        provider=account.provider,
                        model=owner.ci_agent_model,
                        effort=ReasoningEffort(owner.ci_agent_effort),
                        provider_effort=provider_effort(
                            get_provider(account.provider),
                            ReasoningEffort(owner.ci_agent_effort),
                        ),
                    )
    raise ValidationError(
        "Для CI-агентов нужен подключённый аккаунт выбранного провайдера "
        "с выбранной моделью и доступным лимитом"
    )


async def create_ci_runs(
    db: AsyncSession,
    *,
    task: Task,
    repository_id: uuid.UUID,
    key: uuid.UUID,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    expected_revision = None
    for profile in ("unit_lint", "integration"):
        run = await create_gitlab_run(
            db=db,
            task=task,
            repository_id=repository_id,
            check=profile,
            source="agent",
            idempotency_key=uuid.uuid5(key, profile),
            expected_revision=expected_revision,
        )
        expected_revision = (run.remote or {}).get("sha") or (
            run.revision if run.provider == "gitlab" else None
        )
        dispatch_test(run)
        results.append(compact_result(run))
    return results


async def record_agent_failure(run_id: uuid.UUID, message: str, reason: str) -> None:
    """
    Сводка независима от результата; завершённый прогон не перезаписывается.
    """
    async with async_session_factory() as db:
        await db.execute(
            sa.update(TestRun).where(TestRun.id == run_id).values(summary_error=message)
        )
        await db.execute(
            sa.update(TestRun)
            .where(TestRun.id == run_id, TestRun.status.in_(ACTIVE_STATUSES))
            .values(
                status=sa.case((TestRun.cancel_requested, "cancelled"), else_="ci_error"),
                termination_reason=sa.case(
                    (TestRun.cancel_requested, "user_cancelled"),
                    else_=reason,
                ),
                error=message,
                finished_at=datetime.now(UTC),
            )
        )
        await db.commit()


async def execute_ci_agent(run_id: uuid.UUID) -> bool:
    with execution_lock(run_id) as owned:
        if not owned:
            return False
        return await _execute_owned_ci_agent(run_id)


async def _execute_owned_ci_agent(run_id: uuid.UUID) -> bool:
    async with async_session_factory() as db:
        run = (
            await db.execute(
                sa.update(TestRun)
                .where(
                    TestRun.id == run_id,
                    sa.or_(
                        TestRun.status == "queued",
                        sa.and_(
                            TestRun.status == "awaiting_limit",
                            sa.or_(
                                TestRun.next_attempt_at <= datetime.now(UTC),
                                TestRun.next_attempt_at.is_(None),
                                TestRun.cancel_requested,
                            ),
                        ),
                    ),
                )
                .values(
                    status="agent",
                    next_attempt_at=None,
                    heartbeat_at=datetime.now(UTC),
                    started_at=datetime.now(UTC),
                )
                .returning(TestRun)
            )
        ).scalar_one_or_none()
        await db.commit()
        if run is None:
            return False
        task = await db.get(Task, run.task_id)
        assert task is not None
    if await cancelled(run_id):
        await update_run(run_id, status="cancelled", finished_at=datetime.now(UTC))
        await cleanup_run(run_id)
        return False
    config = session_config_dir(task.code) / "test-agents" / str(run_id)
    client = None
    invoked = False
    monitor = None
    deferred = False
    route_reserved = False
    result_message: TurnPayload | None = None
    turn: asyncio.Task[Any] | None = None
    account_error: str | None = None

    async def monitor_agent() -> None:
        async with redis_connection() as redis:
            next_heartbeat = 0.0
            while True:
                now = asyncio.get_running_loop().time()
                if now >= next_heartbeat:
                    await update_run(run_id, heartbeat_at=datetime.now(UTC))
                    await redis.expire(reservation_key(task.created_by, run_id), CI_KEY_TTL_SECONDS)
                    next_heartbeat = now + CI_AGENT_HEARTBEAT_SECONDS
                await asyncio.sleep(CI_GATE_POLL_SECONDS)
                if await cancelled(run_id) and client is not None and turn is not None:
                    turn.cancel()
                    await asyncio.gather(turn, return_exceptions=True)
                    await client.abort_turn()
                    return

    try:
        await prepare_admission_profile(run)
        admission_details: dict[str, Any] = {}
        ticket, wait_reason = await test_admission.acquire(
            docker=docker_command,
            run_id=run_id,
            profile={**run.profile, "_check": run.check, "_agent": True},
            build=not bool(run.profile.get("runner_image")),
            diagnostics=admission_details,
            queued_run=run,
            repository_id=run.repository_id,
        )
        if ticket is None:
            if getattr(run, "created_at", None):
                admission_details["queue_age_seconds"] = max(
                    0, int((datetime.now(UTC) - run.created_at).total_seconds())
                )
            await update_run(
                run_id,
                status="queued",
                next_attempt_at=datetime.now(UTC)
                + timedelta(seconds=test_admission.RESOURCE_RETRY_SECONDS),
                resource_usage={
                    **(run.resource_usage or {}),
                    "wait_reason": wait_reason,
                    "admission": admission_details,
                },
            )
            deferred = True
            return True
        try:
            route = await ci_agent_route(task.created_by, run_id=run_id)
            route_reserved = True
        except CiLimitWaitError as wait:
            await test_admission.release(run_id)
            if await cancelled(run_id):
                await update_run(run_id, status="cancelled", finished_at=datetime.now(UTC))
            else:
                next_attempt = min(
                    wait.until, datetime.now(UTC) + timedelta(seconds=CI_LIMIT_RECHECK_SECONDS)
                )
                await update_run(
                    run_id,
                    status="awaiting_limit",
                    error=str(wait),
                    next_attempt_at=next_attempt,
                    heartbeat_at=None,
                )
                deferred = True
            return deferred
        if await cancelled(run_id):
            await update_run(run_id, status="cancelled", finished_at=datetime.now(UTC))
            return False
        config.mkdir(parents=True, exist_ok=True)

        @tool("execute", "Выполнить назначенную проверку и очистку. Вызвать ровно один раз.", {})
        async def execute(_args: dict[str, Any]) -> dict[str, Any]:
            nonlocal invoked, deferred
            if invoked:
                return response("Проверка уже выполнена", error=True)
            invoked = True
            run.profile = {**run.profile, test_admission.EXECUTION_REQUESTED_KEY: True}
            await update_run(run_id, profile=run.profile)
            await execute_run(run_id)
            async with async_session_factory() as db:
                result = await db.get(TestRun, run_id)
                if result is None:
                    raise NotFoundError("Прогон не найден")
                if result.status == "queued":
                    deferred = True
                return response(compact_result(result))

        async with redis_connection() as redis, llm_session_token(redis, run_id) as token:
            # Восстановленный прогон мог оставить ворота прежней версии.
            await redis.delete(gate_key(run_id), request_key(run_id))
            await publish_route(redis, run_id, route)
            monitor = asyncio.create_task(monitor_agent())
            await update_run(run_id, error=None)
            cli_env = await build_session_cli_env(
                task_id=task.id,
                cwd=Path(task_repos_path(task)),
                config_dir=config,
                session_token=token,
                artifacts_dir=task_artifacts_dir(task.code),
            )
            spec = json.loads(cli_env["TRACKER_SESSION_DOCKER_SPEC"])
            budget = TestResourceBudget.from_environment()
            memory = min(budget.memory // CI_AGENT_BUDGET_DIVISOR, CI_AGENT_MEMORY_LIMIT)
            spec["docker_args"] = [
                arg
                for arg in spec["docker_args"]
                if not arg.startswith(("--memory=", "--memory-swap=", "--cpus=", "--pids-limit="))
            ]
            spec["docker_args"].extend(
                [
                    f"--memory={memory}",
                    f"--memory-swap={memory}",
                    f"--cpus={budget.cpus / CI_AGENT_BUDGET_DIVISOR}",
                    f"--pids-limit={budget.pids}",
                    "--label",
                    f"tracker.test_agent={run_id}",
                ]
            )
            cli_env["TRACKER_SESSION_DOCKER_SPEC"] = json.dumps(spec)
            async with async_session_factory() as prompt_db:
                prompt_texts = await load_prompt_texts(prompt_db)
            options = build_claude_agent_options(
                resume_session_id=None,
                prompt_texts=prompt_texts,
                # CI-исполнитель имеет только execute; profiles/run_command доступны оркестратору.
                test_orchestrator=False,
                cwd=task_repos_path(task),
                # Единственный MCP-инструмент разрешён явно ниже; bypass не нужен
                # и запрещает запуск CLI под root в стандартном образе воркера.
                permission_mode="default",
                mcp_servers={
                    "tracker-tests": create_sdk_mcp_server(
                        name="tracker-tests",
                        tools=[execute],
                    )
                },
                claude_config_dir=str(config),
                enable_remote_control=False,
                cli_path=str(SESSION_CLI_PATH),
                cli_env=cli_env,
            )
            options.tools = []
            options.allowed_tools = ["mcp__tracker-tests__execute"]
            options.max_turns = CI_AGENT_MAX_TURNS

            async def rate_limit(info: RateLimitInfo) -> None:
                if info.status != "rejected":
                    return
                reset = datetime.fromtimestamp(info.resets_at, tz=UTC) if info.resets_at else None
                async with async_session_factory() as db:
                    await mark_account_rate_limited(db, route.account_id, resets_at=reset)

            client = AgentSession(
                client=TrackerSdkClient(options=options, prompt_texts=prompt_texts),
                on_rate_limit=rate_limit,
            )
            async with asyncio.timeout(
                TestExecutionProfile.model_validate(run.profile).total_timeout_seconds
                * (MAX_INFRA_RETRIES + 1)
                + INFRA_RETRY_DELAY_SECONDS * MAX_INFRA_RETRIES
                + CI_AGENT_SHUTDOWN_TIMEOUT_SECONDS
            ):
                await client.connect()
                turn = asyncio.create_task(
                    client.send_and_collect_text(
                        prompt_text("message.ci_agent", prompt_texts), route=route
                    )
                )
                result = await turn
                result_message = result.result
                account_error = result.assistant_error
            if deferred:
                return True
            if (
                (result_message is None or result_message.is_error)
                and account_error in ("rate_limit", "authentication_failed")
            ) or (
                result_message is not None
                and result_message.api_error_status == HTTPStatus.TOO_MANY_REQUESTS
            ):
                async with async_session_factory() as db:
                    if account_error == "authentication_failed":
                        await require_login(db, route.account_id)
                    else:
                        await mark_account_rate_limited(db, route.account_id, resets_at=None)
                raise ConflictError(
                    "CI-агент завершился из-за ограничения или недоступности аккаунта"
                )
            if result_message is None or result_message.is_error:
                raise ConflictError("CI-агент не завершил сессию успешно")
            if not invoked:
                raise ConflictError("CI-агент завершился без запуска назначенной проверки")
            if not result_message.result or not result_message.result.strip():
                raise ConflictError("CI-агент не вернул сводку; используйте технический результат")
            await update_run(
                run_id,
                summary=clip(
                    redact(result_message.result, run.profile.get("environment", {})),
                    SUMMARY_BYTES,
                ),
                summary_error=None,
            )
    except asyncio.CancelledError:
        await record_agent_failure(run_id, "Сессия CI-агента была прервана", "agent_cancelled")
        logger.warning("ci_agent_cancelled", run_id=str(run_id))
        raise
    except Exception as exc:
        if deferred:
            return True
        reason = "agent_error"
        agent_exit = getattr(exc, "exit_code", None)
        # Только отрицательный returncode процесса прямо подтверждает сигнал.
        if isinstance(agent_exit, int) and agent_exit < 0:
            reason = "agent_signal"
        elif isinstance(agent_exit, int) and agent_exit > 0:
            reason = "unknown_exit"
        elif isinstance(exc, TimeoutError):
            reason = "agent_timeout"
        await record_agent_failure(
            run_id,
            clip(
                redact(str(exc) or type(exc).__name__, run.profile.get("environment", {})),
                CI_AGENT_ERROR_BYTES,
            ),
            reason,
        )
        logger.warning(
            "ci_agent_failed",
            run_id=str(run_id),
            error_type=type(exc).__name__,
            exit_code=agent_exit,
        )
    finally:
        if monitor is not None:
            monitor.cancel()
            try:
                await monitor
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("ci_agent_monitor_failed", run_id=str(run_id))
        if client is not None:
            if turn is not None and turn.cancelled():
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await client.abort_turn()
            with contextlib.suppress(Exception):
                await client.disconnect()
        if not deferred or route_reserved:
            async with redis_connection() as redis:
                await redis.delete(
                    gate_key(run_id), request_key(run_id), reservation_key(task.created_by, run_id)
                )
        if deferred and invoked:
            # SDK уже отключён. Убираем старый резерв только после подтверждения
            # очистки агента и окружения, сохраняя очередь и запрет дублей.
            await update_run(run_id, termination_reason="resource_wait", cleanup_status="pending")
            # Ошибка остаётся в cleanup_error; внешний обработчик назначит
            # ограниченный повтор очистки, а не новую команду.
            with contextlib.suppress(RuntimeError, OSError, TimeoutError):
                await cleanup_run(run_id, reschedule_retries=False)
        elif not deferred:
            with contextlib.suppress(RuntimeError, OSError, TimeoutError):
                await cleanup_run(run_id)
    return deferred
