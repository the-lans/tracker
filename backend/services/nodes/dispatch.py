"""Диспетчеризация по типу ноды.

Текстовый промт рендерится целиком. У настроенной нативной слэш-команды
рендерятся только аргументы; имя и ручной ввод в чате остаются буквальными.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError as SchemaValidationError

from app_logging.app_logs import write_app_log
from clients.agent_session import AgentSession as ClaudeCodeSession
from clients.claude_agent import UserWaitClock
from db.models.enums import AppLogLevel, NodeLogStatus, NodeType, PermissionMode, ReasoningEffort
from db.models.logs import NodeLog
from db.models.tasks import Task
from services.agent_metrics import TurnProgress
from services.agent_prompts import recovery_notice
from services.failure_classification import is_transient_assistant_error
from services.llm_account_choice import LlmLimitWaitError, NoLlmAccountAvailableError
from services.llm_routing import TurnRoute
from services.node_history import EMPTY_NODE_CONTEXT_HISTORY, NodeContextHistory
from services.nodes.script import ScriptExecutionResult, run_script_node
from services.plan_execution import (
    PLAN_ACCEPTED,
    PLAN_IMPLEMENTING,
    PLAN_PLANNING,
    PLAN_RESULT_COMPLETED,
    PlanImplementationResult,
    implementation_prompt,
)
from services.plan_mode import record_plan_auto_accept
from services.task_artifacts import task_artifacts_dir
from services.template_context import (
    RenderedText,
    build_task_context,
    render_for_task,
    resolve_task_env,
)
from services.templating import render_slash_arguments

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.pipelines import Node
    from services.command_arguments import CommandArguments
    from services.plan_mode import ActiveNodeContext


async def resolve_node_prompt(
    db_session: AsyncSession,
    *,
    node: Node,
    task: Task,
    history: NodeContextHistory = EMPTY_NODE_CONTEXT_HISTORY,
    arguments: CommandArguments | None = None,
) -> RenderedText:
    """Возвращает итоговый текст для отправки в сессию и его показываемый вид.

    ``slash_command``: имя буквально, настроенные аргументы — через общий
    рендер полей задачи, без повторной обработки значений.
    ``arguments`` — аргументы промта библиотеки, на который ссылается нода
    пайплайна (раздел 7.6); слэш-команде они дописываются через пробел, как
    при вызове `/имя аргументы`; к этому моменту они уже подставлены.
    """
    if node.node_type is NodeType.SLASH_COMMAND:
        if node.command_invocation is None:
            message = "У ноды slash_command не заполнен command_invocation"
            raise ValueError(message)
        return RenderedText.literal(
            _with_arguments(
                render_slash_arguments(node.command_invocation, context=build_task_context(task)),
                arguments,
            )
        )

    if node.prompt_template is None:
        message = f"У ноды {node.node_type} не заполнен prompt_template"
        raise ValueError(message)
    return await render_for_task(
        db_session,
        task=task,
        template=node.prompt_template,
        history=history,
        last_n=node.llm_output_last_n,
        node_guide_url=node_guide_url(node),
        arguments=arguments,
    )


def _with_arguments(invocation: str, arguments: CommandArguments | None) -> str:
    if arguments is None or not arguments.raw.strip():
        return invocation
    return f"{invocation} {arguments.raw.strip()}"


def node_guide_url(node: Node) -> str | None:
    """Раздел 5: `{{node.guide_url}}` — гайд «Обычного промта»; у прочих типов поля нет."""
    return (
        node.guide_url
        if node.node_type is NodeType.PLAIN_PROMPT or node.library_plan_mode
        else None
    )


async def resolve_node_prompt_or_none(
    db_session: AsyncSession,
    *,
    node: Node,
    task: Task,
    history: NodeContextHistory = EMPTY_NODE_CONTEXT_HISTORY,
    arguments: CommandArguments | None = None,
) -> RenderedText | None:
    """`None` для `script`-нод (у них нет промта); иначе — `resolve_node_prompt`."""
    if node.node_type is NodeType.SCRIPT:
        return None
    return await resolve_node_prompt(
        db_session,
        node=node,
        task=task,
        history=history,
        arguments=arguments,
    )


def logged_prompt(node: Node, prompt: RenderedText | None) -> str | None:
    """
    `node_logs.rendered_prompt`: промт с замаскированными секретами
    (раздел 19.4); у слэш-команды и скрипта записи промта нет.
    """
    if prompt is None or node.node_type is NodeType.SLASH_COMMAND:
        return None
    return prompt.display


def sent_prompt(prompt: RenderedText | None) -> str | None:
    """Текст, который уходит в сессию: с настоящими значениями переменных."""
    return prompt.text if prompt is not None else None


async def resolve_script_env_or_none(
    db_session: AsyncSession,
    *,
    node: Node,
    task: Task,
) -> dict[str, str] | None:
    """Переменные окружения задачи — только для `script`-нод (раздел 11.4)."""
    if node.node_type is not NodeType.SCRIPT:
        return None
    return await resolve_task_env(db_session, task_id=task.id)


@dataclass(frozen=True, slots=True)
class NodeExecutionOutcome:
    """
    ``is_transient`` (раздел 17.3) — имеет ли смысл повтор неуспешной попытки;
    ``session_lost`` — процесс CLI упал, и перед повтором сессию нужно
    переподключить. ``error_message`` видит пользователь в ленте,
    ``error_details`` — только `app_logs` (раздел 17.2).
    """

    success: bool
    result_payload: str | None = None
    plan_result: PlanImplementationResult | None = None
    llm_output_text: str | None = None
    script_stdout: str | None = None
    script_exit_code: int | None = None
    error_message: str | None = None
    error_details: str | None = None
    is_transient: bool = True
    session_lost: bool = False
    interrupted: bool = False
    # Отказ инструмента публикации — не сбой SDK и не повод менять LLM-аккаунт.
    operation_failed: bool = False
    # Аккаунт, модель и уровень хода (раздел 19.7); у скриптов — None.
    route: TurnRoute | None = None
    # Все аккаунты оказались на пороге уже после ворот лимита: до когда ждать.
    limit_wait_until: datetime | None = None


async def record_sdk_failure(
    outcome: NodeExecutionOutcome,
    *,
    task_id: uuid.UUID,
    node_id: uuid.UUID | None,
    source: str,
) -> None:
    """
    Раздел 17.2: ошибка взаимодействия с Claude Agent SDK — падение процесса
    CLI или постоянная ошибка ответа (раздел 17.3) — пишется в `app_logs`.
    Сбои скриптов и таймауты сюда не относятся.
    """
    if (
        outcome.success
        or outcome.operation_failed
        or outcome.plan_result is not None
        or (outcome.is_transient and not outcome.session_lost)
    ):
        return
    await write_app_log(
        level=AppLogLevel.ERROR,
        source=source,
        message=f"Ошибка Claude Agent SDK: {outcome.error_details or outcome.error_message}",
        context={
            "node_id": str(node_id) if node_id is not None else None,
            "session_lost": outcome.session_lost,
            "is_transient": outcome.is_transient,
        },
        task_id=task_id,
    )


async def execute_llm_node(
    claude_session: ClaudeCodeSession,
    prompt: str,
    *,
    effort: ReasoningEffort | None = None,
    node_type: NodeType | None = None,
    boundary: bool = True,
) -> NodeExecutionOutcome:
    """
    Выполняет `plain_prompt`/`slash_command` — единая точка обращения к сессии
    (раздел 6.2). Нет доступного LLM-аккаунта или все на пороге после ворот
    лимита — сбой, временный для ноды пайплайна (раздел 19.7, п. 5): повтор
    выберет аккаунт заново. ``boundary`` — ход начинает ноду, её повтор или
    ручной запрос (раздел 19.7): только тогда аккаунт меняется со сжатием.
    """
    try:
        turn = await claude_session.send_and_collect_text(
            prompt,
            effort=effort,
            node_type=node_type,
            boundary=boundary,
        )
    except NoLlmAccountAvailableError as exc:
        return NodeExecutionOutcome(success=False, error_message=exc.message)
    except LlmLimitWaitError as exc:
        return NodeExecutionOutcome(
            success=False,
            error_message=exc.message,
            limit_wait_until=exc.until,
        )
    if turn.is_error:
        # Отклонённый вход и лимит временны, только пока у автора есть другой аккаунт.
        is_transient = turn.account_transient
        if is_transient is None:
            is_transient = is_transient_assistant_error(turn.assistant_error)
        return NodeExecutionOutcome(
            success=False,
            llm_output_text=turn.text,
            error_message=turn.result.result or "Сессия вернула ошибку",
            interrupted=turn.assistant_error is None
            and turn.result.api_error_status is None
            and turn.result.terminal_reason in {"aborted_streaming", "aborted_tools"},
            is_transient=is_transient,
            route=turn.route,
        )
    if publication_error := claude_session.publication_error():
        return NodeExecutionOutcome(
            success=False,
            llm_output_text=turn.text,
            error_message=publication_error,
            operation_failed=True,
            is_transient=False,
            route=turn.route,
        )
    return NodeExecutionOutcome(
        success=True,
        llm_output_text=turn.text,
        route=turn.route,
        result_payload=turn.result.result,
    )


TIMEOUT_MESSAGE = "Превышен таймаут выполнения"

# Пока ход ждёт решения пользователя, срок не идёт: ждём не чаще раза в
# секунду, даже если до таймаута оставались доли секунды.
_USER_WAIT_POLL_SECONDS = 1.0


async def _run_within_active_time(
    turn: Coroutine[Any, Any, NodeExecutionOutcome],
    *,
    timeout_seconds: float,
    clock: UserWaitClock,
    progress: Callable[[], TurnProgress] | None = None,
) -> NodeExecutionOutcome:
    """
    Таймаут по неактивности (раздел 7.4): срок отсчитывается от последнего
    события хода (``progress``: ответ модели, вызов или результат инструмента),
    а при его отсутствии — от начала хода; каждое новое событие продлевает его.
    Время, пока ход ждёт решения пользователя (`clock`), в срок не входит
    (раздел 7.3).
    """
    running = asyncio.ensure_future(turn)
    started = time.monotonic()
    waited_before = clock.waited_seconds()
    try:
        while True:
            reference, waited_at_reference = started, waited_before
            current = progress() if progress is not None else None
            if (
                current is not None
                and current.last_activity_at is not None
                and current.last_activity_at > started
            ):
                reference, waited_at_reference = (
                    current.last_activity_at,
                    current.waited_at_activity,
                )
            idle = time.monotonic() - reference - (clock.waited_seconds() - waited_at_reference)
            remaining = timeout_seconds - idle
            if remaining <= 0:
                raise TimeoutError
            if clock.is_waiting():
                remaining = max(remaining, _USER_WAIT_POLL_SECONDS)
            done, _ = await asyncio.wait({running}, timeout=remaining)
            if done:
                return running.result()
    finally:
        if not running.done():
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running


async def execute_llm_node_with_timeout(
    claude_session: ClaudeCodeSession,
    prompt: str,
    *,
    timeout_seconds: float,
    effort: ReasoningEffort | None = None,
    node_type: NodeType | None = None,
    boundary: bool = True,
) -> NodeExecutionOutcome:
    """Раздел 3.1: `timeout_seconds` применяется одинаково к нодам пайплайна
    и к запускам из библиотеки, для ЛЮБОГО типа ноды — включая LLM-ноды, не
    только `script`. У LLM-ноды это таймаут по неактивности: срок идёт от
    последнего события хода, а не от начала (раздел 7.4). При истечении
    таймаута сессия прерывается
    (`abort_turn()`), чтобы не оставлять зависший запрос в SDK и не отдать
    хвост прерванного хода следующему запросу.
    """
    try:
        return await _run_within_active_time(
            execute_llm_node(
                claude_session,
                prompt,
                effort=effort,
                node_type=node_type,
                boundary=boundary,
            ),
            timeout_seconds=timeout_seconds,
            clock=claude_session.user_wait_clock,
            progress=lambda: claude_session.turn_progress,
        )
    except TimeoutError:
        partial_text = claude_session.take_partial_turn_text()
        await claude_session.abort_turn()
        return NodeExecutionOutcome(
            success=False,
            llm_output_text=partial_text,
            error_message=(f"{TIMEOUT_MESSAGE} ({claude_session.turn_progress.timeout_details()})"),
            route=claude_session.turn_route,
        )


# Раздел 11.4: пути задачи в окружении script-контейнера.
SCRIPT_REPOS_PATH_ENV = "TASK_REPOS_PATH"
SCRIPT_ARTIFACTS_PATH_ENV = "TASK_ARTIFACTS_PATH"


async def execute_script_node(
    node: Node,
    *,
    repos_path: Path,
    timeout_seconds: int,
    runner_image: str | None = None,
    env: Mapping[str, str] | None = None,
    arguments: tuple[str, ...] = (),
) -> NodeExecutionOutcome:
    """
    Выполняет `script` в изолированном Docker-контейнере (раздел 11.4, 19.3).

    ``runner_image`` — образ, выбранный вызывающим кодом при запуске
    (`services/system_settings.py::resolve_runner_image`); ``env`` —
    переменные окружения задачи (`services/template_context.py::resolve_task_env`).
    Каталог артефактов задачи (раздел 14.3) монтируется рядом с репозиториями:
    директория репозиториев названа кодом задачи (`task_workspace.task_root`).
    """
    if node.script_content is None or node.script_language is None:
        message = "У ноды script не заполнены script_content/script_language"
        raise ValueError(message)
    artifacts_path = task_artifacts_dir(repos_path.name)
    result: ScriptExecutionResult = await run_script_node(
        script_content=node.script_content,
        script_language=node.script_language,
        docker_image=runner_image or node.docker_image,
        repos_path=repos_path,
        timeout_seconds=timeout_seconds,
        # Текст скрипта шаблонизатор не обрабатывает — пути задачи скрипт
        # узнаёт из окружения; переменные задачи их не перекрывают.
        env={
            **(env or {}),
            SCRIPT_REPOS_PATH_ENV: str(repos_path),
            SCRIPT_ARTIFACTS_PATH_ENV: str(artifacts_path),
        },
        artifacts_path=artifacts_path,
        arguments=arguments,
    )
    success = result.exit_code == 0 and not result.timed_out
    error_message = None
    if not success:
        error_message = (
            "Скрипт превысил таймаут" if result.timed_out else f"Код возврата {result.exit_code}"
        )
    return NodeExecutionOutcome(
        success=success,
        script_stdout=result.stdout,
        script_exit_code=result.exit_code,
        error_message=error_message,
    )


async def execute_plan_prompt_node(
    claude_session: ClaudeCodeSession,
    prompt: str,
    *,
    db_session: AsyncSession,
    node_log_id: uuid.UUID,
    timeout_seconds: float,
    effort: ReasoningEffort | None = None,
    active_node_context: ActiveNodeContext | None = None,
) -> NodeExecutionOutcome:
    """
    Раздел 9.1: переводит сессию в `permission_mode="plan"` перед отправкой.

    Callback сохраняет принятие плана и завершает ход планирования.
    Следующий ход реализует сохранённый план в выбранном режиме разрешений.
    При восстановлении принятого плана планирование повторно не запускается;
    итог ноды определяется результатом реализации.
    """
    node_log = await db_session.get(NodeLog, node_log_id, populate_existing=True)
    assert node_log is not None
    state = node_log.plan_execution or {}
    plan = state.get("plan")
    planning_boundary = True
    while not isinstance(plan, str) or not plan.strip():
        node_log.plan_execution = {"phase": PLAN_PLANNING}
        await db_session.commit()
        await claude_session.set_permission_mode("plan")
        outcome = await execute_llm_node_with_timeout(
            claude_session,
            prompt,
            timeout_seconds=timeout_seconds,
            effort=effort,
            node_type=NodeType.PLAN_PROMPT,
            boundary=planning_boundary,
        )
        await db_session.refresh(node_log)
        state = node_log.plan_execution or {}
        plan = state.get("plan")
        # Старые адаптеры/сессии могут записать принятие только в прежние поля.
        if not plan and node_log.status is NodeLogStatus.SUCCESS:
            plan = node_log.pending_plan_text
        if not plan and outcome.success and not node_log.pending_plan_text:
            task = await db_session.get(Task, node_log.task_id, populate_existing=True)
            candidate = outcome.result_payload or outcome.llm_output_text
            if task is not None and task.auto_accept_plan and candidate and candidate.strip():
                await record_plan_auto_accept(
                    db_session,
                    node_log_id=node_log.id,
                    task_id=task.id,
                    plan_text=candidate.strip(),
                    output_offset=active_node_context.output_offset()
                    if active_node_context
                    else None,
                )
                await db_session.refresh(node_log)
                state = node_log.plan_execution or {}
                plan = state.get("plan")
        if not isinstance(plan, str) or not plan.strip():
            if not outcome.success:
                return outcome
            candidate = outcome.result_payload or outcome.llm_output_text
            if (
                candidate
                and candidate.strip()
                and active_node_context is not None
                and active_node_context.request_planning_input is not None
            ):
                # Человек может отвечать часами: read-транзакция не должна занимать соединение.
                await db_session.commit()
                # Отдельная задача ожидания сохраняет штатную отмену через ActiveNodeContext.
                answer: str | None = await asyncio.ensure_future(
                    active_node_context.request_planning_input(candidate.strip())
                )
                if answer is not None:
                    prompt = claude_session.prompt_text("message.plan_clarification").format(
                        answer=answer
                    )
                    planning_boundary = False
                    continue
            return NodeExecutionOutcome(
                success=False,
                llm_output_text=outcome.llm_output_text,
                error_message="План не был принят (ExitPlanMode не подтверждён)",
                route=outcome.route,
            )
        # Принятие и ID завершённого хода сохраняются до начала реализации.
        task = await db_session.get(Task, node_log.task_id, populate_existing=True)
        assert task is not None
        if claude_session.session_id is not None:
            task.session_id = claude_session.session_id
        state = {**state, "phase": PLAN_ACCEPTED, "plan": plan}
        node_log.plan_execution = state
        node_log.status = NodeLogStatus.RUNNING
        node_log.finished_at = None
        await db_session.commit()
        # Успех принятия не должен скрыть сбой транспорта при окончании хода.
        if not outcome.success and not outcome.interrupted:
            return outcome
    state = {key: value for key, value in state.items() if key != "result"}
    state = {**state, "phase": PLAN_IMPLEMENTING, "plan": plan}
    node_log.plan_execution = state
    node_log.pending_plan_text = plan
    node_log.status = NodeLogStatus.RUNNING
    node_log.finished_at = None
    node_log.decision_output_offset = 0
    await db_session.commit()
    await _apply_accepted_plan_mode(claude_session, db_session=db_session, task_id=node_log.task_id)
    if active_node_context is not None:
        active_node_context.activate(node_log_id=node_log.id, task_id=node_log.task_id)
    outcome = await execute_llm_node_with_timeout(
        claude_session,
        implementation_prompt(
            plan,
            recovery_notice=recovery_notice(state, resolve=claude_session.prompt_text),
            template=claude_session.prompt_text("message.plan_implementation"),
        ),
        timeout_seconds=timeout_seconds,
        effort=effort,
        node_type=NodeType.PLAIN_PROMPT,
    )
    outcome = _plan_implementation_outcome(outcome)
    if outcome.plan_result is not None:
        node_log.plan_execution = {**state, "result": outcome.plan_result.model_dump()}
        await db_session.commit()
    return outcome


def _plan_implementation_outcome(outcome: NodeExecutionOutcome) -> NodeExecutionOutcome:
    if not outcome.success:
        return outcome
    try:
        result = PlanImplementationResult.model_validate_json(outcome.result_payload or "")
    except SchemaValidationError:
        return replace(
            outcome,
            success=False,
            is_transient=False,
            error_message="Агент не передал корректный структурированный результат реализации",
        )
    return replace(
        outcome,
        success=result.status == PLAN_RESULT_COMPLETED,
        plan_result=result,
        llm_output_text=result.summary,
        error_message=result.summary if result.status != PLAN_RESULT_COMPLETED else None,
        is_transient=False,
    )


async def _apply_accepted_plan_mode(
    claude_session: ClaudeCodeSession,
    *,
    db_session: AsyncSession,
    task_id: uuid.UUID,
) -> None:
    """
    Режим, выбранный при принятии плана, действует с хода реализации.
    """
    task = await db_session.get(Task, task_id, populate_existing=True)
    mode = task.current_permission_mode if task is not None else None
    accepted_mode = mode or PermissionMode.ACCEPT_EDITS
    await claude_session.set_permission_mode(accepted_mode.value)


async def execute_node(
    node: Node,
    *,
    prompt: str | None,
    claude_session: ClaudeCodeSession,
    repos_path: Path,
    timeout_seconds: int,
    db_session: AsyncSession | None = None,
    node_log_id: uuid.UUID | None = None,
    runner_image: str | None = None,
    script_env: Mapping[str, str] | None = None,
    script_args: tuple[str, ...] = (),
    active_node_context: ActiveNodeContext | None = None,
) -> NodeExecutionOutcome:
    """Единая точка диспетчеризации по `node_type` (раздел 11.1: "тип ноды
    определяет способ выполнения, но не создаёт отдельную сущность").

    Общая для пайплайна (раздел 11.7 — с retry) и библиотеки/свободного
    промта (раздел 7.4/8 — без retry): решение "повторять ли" принимает
    вызывающий код, эта функция выполняет ровно одну попытку.

    ``db_session``/``node_log_id`` нужны ТОЛЬКО для `plan_prompt` (раздел
    9.5: он существует исключительно внутри пайплайна, поэтому только
    `services/pipeline_orchestrator.py` передаёт эти аргументы).
    """
    if node.node_type is NodeType.SCRIPT and node.test_repository_id is not None:
        from services.test_runs import execute_node_check

        if db_session is None or node_log_id is None:
            raise ValueError("Проверка требует контекста выполнения ноды")
        success, stdout, exit_code, error = await execute_node_check(
            db=db_session,
            node=node,
            node_log_id=node_log_id,
        )
        return NodeExecutionOutcome(
            success=success,
            script_stdout=stdout,
            script_exit_code=exit_code,
            error_message=error,
        )
    if node.node_type is NodeType.SCRIPT:
        return await execute_script_node(
            node,
            repos_path=repos_path,
            timeout_seconds=timeout_seconds,
            runner_image=runner_image,
            env=script_env,
            arguments=script_args,
        )
    if node.test_repository_id is not None and prompt is not None:
        prompt += claude_session.prompt_text("message.test_environment").format(
            repository_id=node.test_repository_id,
        )
    if prompt is None:
        message = f"Для ноды типа {node.node_type} не передан prompt"
        raise ValueError(message)
    if node.node_type is NodeType.PLAN_PROMPT:
        if db_session is None or node_log_id is None:
            message = "plan_prompt требует db_session и node_log_id"
            raise ValueError(message)
        return await execute_plan_prompt_node(
            claude_session,
            prompt,
            db_session=db_session,
            node_log_id=node_log_id,
            timeout_seconds=timeout_seconds,
            effort=node.reasoning_effort,
            active_node_context=active_node_context,
        )
    return await execute_llm_node_with_timeout(
        claude_session,
        prompt,
        timeout_seconds=timeout_seconds,
        effort=node.reasoning_effort,
        node_type=node.node_type,
    )
