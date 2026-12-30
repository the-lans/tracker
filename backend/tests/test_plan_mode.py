"""Тесты `services/plan_mode.py` (этап 8 плана реализации: раздел 9 ТЗ).

`can_use_tool` тестируется напрямую как ЛЮБОЙ вызывающий его SDK код бы
делал — с синтетическими ``tool_name``/``tool_input``/``context`` — реальный
`ClaudeSDKClient` для этого не нужен (см. общий подход в
`tests/test_claude_agent.py`).
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa
import structlog
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import (
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    PermissionMode,
    TaskStatus,
    UserRole,
)
from db.models.logs import NodeLog
from db.models.pipelines import Node
from db.models.tasks import Task
from db.models.users import User
from prompts.agent import (
    CONTEXT_ONLY_TOOL_DENIED,
    PLAN_ACCEPTED_MESSAGE,
    PLAN_ACCEPTED_TOOL_DENIED,
    PLAN_MODE_WRITE_DENIED,
    PLAN_REVISE_DENIED,
    PLANNING_NOT_ACTIVE_DENIED,
    TOOL_DENIED_BY_USER,
)
from services.notifications import NotificationEvent
from services.plan_mode import (
    CUSTOM_ANSWER_OPTION,
    DEFAULT_PLAN_OPTIONS,
    PREVIOUS_QUESTION_OPTION,
    TOOL_APPROVAL_ALLOW,
    TOOL_APPROVAL_DENY,
    TOOL_APPROVAL_OPTIONS,
    ActiveNodeContext,
    PlanDecisionOption,
    answer_from_resolution,
    apply_plan_decision,
    build_can_use_tool_callback,
    decide_plan_auto_completion,
    encode_decision,
    parse_decision,
    record_user_decision,
)
from services.plan_tools import plan_tool_permission
from services.task_editing import update_task
from services.task_signal import publish_task_signal
from services.task_status import plan_accepted_in_run
from tests.fakes import patch_plan_mode_signals

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from claude_agent_sdk.types import CanUseTool

_TEST_TOOL_CONTEXT = ToolPermissionContext()


async def _make_task_with_running_node_log(
    db_session: AsyncSession,
    *,
    status: TaskStatus = TaskStatus.IN_PROGRESS,
) -> tuple[Task, NodeLog]:
    user = User(email=f"{uuid.uuid4()}@example.com", role=UserRole.USER)
    db_session.add(user)
    await db_session.flush()
    task = Task(
        code=f"RR-{uuid.uuid4().hex[:5]}",
        title="t",
        description="d",
        created_by=user.id,
        status=status,
    )
    db_session.add(task)
    await db_session.flush()
    node_log = NodeLog(
        task_id=task.id,
        trigger_type=NodeLogTriggerType.PIPELINE,
        status=NodeLogStatus.RUNNING,
    )
    db_session.add(node_log)
    await db_session.flush()
    return task, node_log


def _non_closing_session_factory(
    db_session: AsyncSession,
) -> Callable[[], AbstractAsyncContextManager[AsyncSession]]:
    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncSession]:
        yield db_session

    return factory


def test_apply_plan_decision_accept_auto() -> None:
    result = apply_plan_decision(PlanDecisionOption.ACCEPT_AUTO)

    assert result.allow is True
    assert result.updated_permission_mode is PermissionMode.ACCEPT_EDITS


def test_apply_plan_decision_accept_default() -> None:
    result = apply_plan_decision(PlanDecisionOption.ACCEPT_DEFAULT)

    assert result.allow is True
    assert result.updated_permission_mode is PermissionMode.DEFAULT


def test_apply_plan_decision_revise_denies_and_keeps_feedback() -> None:
    result = apply_plan_decision(PlanDecisionOption.REVISE, feedback_text="добавь тесты")

    assert result.allow is False
    assert result.updated_permission_mode is None
    assert result.feedback_text == "добавь тесты"


def test_apply_plan_decision_raises_for_unknown_option() -> None:
    with pytest.raises(ValueError, match="Неизвестный вариант"):
        apply_plan_decision("bogus")


def test_encode_decision_without_feedback_returns_bare_option_id() -> None:
    assert encode_decision(PlanDecisionOption.ACCEPT_DEFAULT) == PlanDecisionOption.ACCEPT_DEFAULT


def test_encode_decode_decision_round_trip_with_feedback() -> None:
    encoded = encode_decision(PlanDecisionOption.REVISE, feedback_text="добавь тесты")

    option_id, feedback_text = parse_decision(encoded)

    assert option_id == PlanDecisionOption.REVISE
    assert feedback_text == "добавь тесты"


def test_parse_decision_without_feedback_returns_none() -> None:
    option_id, feedback_text = parse_decision(PlanDecisionOption.ACCEPT_AUTO)

    assert option_id == PlanDecisionOption.ACCEPT_AUTO
    assert feedback_text is None


def test_decide_plan_auto_completion_returns_none_when_disabled() -> None:
    assert decide_plan_auto_completion(auto_accept_plan=False) is None


def test_decide_plan_auto_completion_returns_decision_when_enabled() -> None:
    result = decide_plan_auto_completion(auto_accept_plan=True)

    assert result is not None
    assert result.allow is True
    assert result.updated_permission_mode is PermissionMode.ACCEPT_EDITS


async def test_callback_allows_uninterecepted_tools_immediately(db_session: AsyncSession) -> None:
    context = ActiveNodeContext()
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db_session),
        redis_client=Redis(),  # не используется для неперехватываемых инструментов
    )

    result = await callback("Read", {"path": "x"}, _TEST_TOOL_CONTEXT)

    assert result.behavior == "allow"


async def test_callback_denies_when_no_active_node_context(db_session: AsyncSession) -> None:
    context = ActiveNodeContext()  # node_log_id/task_id не выставлены
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db_session),
        redis_client=Redis(),
    )

    result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

    assert result.behavior == "deny"


async def _accepted_plan_log(db_session: AsyncSession, task: Task) -> NodeLog:
    """Нода `plan_prompt` текущего прогона с принятым планом."""
    node = Node(
        created_by=task.created_by,
        name="Plan",
        node_type=NodeType.PLAN_PROMPT,
        prompt_template="Спланируй",
        is_library_item=True,
        timeout_seconds=60,
        max_retries=1,
    )
    db_session.add(node)
    await db_session.flush()
    log = NodeLog(
        task_id=task.id,
        node_id=node.id,
        trigger_type=NodeLogTriggerType.PIPELINE,
        status=NodeLogStatus.SUCCESS,
        started_at=datetime.now(UTC),
        pending_plan_text="1. Реализовать план",
        user_input_text=PlanDecisionOption.ACCEPT_AUTO,
    )
    db_session.add(log)
    await db_session.flush()
    return log


class TestPlanAfterAccept:
    """Окно плана после принятого плана и до него (раздел 9.5, 14.4)."""

    @pytest.mark.parametrize("tool_name", ["ExitPlanMode", "EnterPlanMode"])
    @pytest.mark.parametrize("auto_accept_plan", [True, False])
    @pytest.mark.parametrize("manually", [True, False])
    async def test_plan_tools_denied_after_accept(
        self,
        db_session: AsyncSession,
        tool_name: str,
        auto_accept_plan: bool,
        manually: bool,
    ) -> None:
        """
        После принятого плана агент вызывает ExitPlanMode сам — окно плана не открывается.
        """
        task, node_log = await _make_task_with_running_node_log(db_session)
        plan = await _accepted_plan_log(db_session, task)
        if manually:
            plan.trigger_type = NodeLogTriggerType.FREEFORM_MANUAL
            plan.node_id = None
            plan.user_input_text = encode_decision(
                PlanDecisionOption.ACCEPT_DEFAULT, feedback_text="Уточнение"
            )
        task.auto_accept_plan = auto_accept_plan
        await db_session.flush()
        context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id)
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=Redis(),  # не используется: ожидания решения нет
        )

        with structlog.testing.capture_logs() as logs:
            result = await callback(tool_name, {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

        assert result.behavior == "deny"
        assert result.message == PLANNING_NOT_ACTIVE_DENIED
        skipped = [e for e in logs if e["event"] == "plan_review_skipped"]
        assert [(e["tool_name"], e["task_id"]) for e in skipped] == [(tool_name, str(task.id))]
        await db_session.refresh(node_log)
        assert node_log.pending_plan_text is None
        assert node_log.status is NodeLogStatus.RUNNING
        await db_session.refresh(task)
        assert task.status is TaskStatus.IN_PROGRESS

    async def test_chat_plan_review(self, db_session: AsyncSession) -> None:
        """
        Чат «Уточняется»: плана в прогоне ещё не принимали — план идёт на ревью (14.4).
        """
        task, node_log = await _make_task_with_running_node_log(db_session)
        task.auto_accept_plan = True
        await db_session.flush()
        context = ActiveNodeContext(
            node_log_id=node_log.id, task_id=task.id
        )  # plan_mode не включён: ход чата, а не ноды планирования
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=Redis(),
        )

        result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

        assert _plan_accepted(result)
        await db_session.refresh(node_log)
        assert node_log.pending_plan_text == "1. Сделать X"

    async def test_new_plan_node_has_review(
        self,
        db_session: AsyncSession,
    ) -> None:
        """
        Следующая нода `plan_prompt` снова планирует: окно плана у неё остаётся.
        """
        task, node_log = await _make_task_with_running_node_log(db_session)
        await _accepted_plan_log(db_session, task)
        callback = _callback(db_session, task, node_log, auto_accept_plan=True, plan_mode=True)

        result = await callback("ExitPlanMode", {"plan": "1. Новый план"}, _TEST_TOOL_CONTEXT)

        assert _plan_accepted(result)


class TestPlanValidation:
    @pytest.mark.parametrize("tool_input", [{}, {"plan": " \n "}, {"plan": ["не текст"]}])
    async def test_invalid_plan_is_rejected(
        self, db_session: AsyncSession, tool_input: dict[str, object]
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        callback = _callback(db_session, task, node_log, auto_accept_plan=True, plan_mode=True)

        result = await callback("ExitPlanMode", tool_input, _TEST_TOOL_CONTEXT)

        assert isinstance(result, PermissionResultDeny)
        assert not result.interrupt
        await db_session.refresh(node_log)
        assert node_log.status is NodeLogStatus.RUNNING
        assert node_log.pending_plan_text is None


async def test_callback_auto_accepts_plan_without_waiting(db_session: AsyncSession) -> None:
    task, node_log = await _make_task_with_running_node_log(db_session)
    task.auto_accept_plan = True
    await db_session.flush()
    context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db_session),
        redis_client=Redis(),  # не используется — путь auto_accept не ждёт сигнала
    )

    result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

    assert _plan_accepted(result)
    await db_session.refresh(node_log)
    assert node_log.pending_plan_text == "1. Сделать X"
    assert node_log.user_input_text == PlanDecisionOption.ACCEPT_AUTO
    assert node_log.status is NodeLogStatus.SUCCESS
    await db_session.refresh(task)
    assert task.current_permission_mode is PermissionMode.ACCEPT_EDITS


async def _review_plan_with_decision(
    db_session: AsyncSession,
    redis_client: Redis,
    decision: str,
) -> tuple[Task, NodeLog, PermissionResultAllow | PermissionResultDeny]:
    """План на ревью; пользователь вскоре выбирает ``decision`` в виджете."""
    task, node_log = await _make_task_with_running_node_log(db_session)
    context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db_session),
        redis_client=redis_client,
        decision_wait_timeout_seconds=5.0,
    )

    async def _resolve_soon() -> None:
        await asyncio.sleep(0.1)
        node_log.user_input_text = decision
        await db_session.commit()
        await publish_task_signal(redis_client, task.id)

    resolver = asyncio.create_task(_resolve_soon())
    try:
        result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)
    finally:
        await resolver
    return task, node_log, result


async def test_callback_marks_awaiting_decision_and_resolves_plan_review(
    db_session: AsyncSession,
    redis_client: Redis,
) -> None:
    task, node_log, result = await _review_plan_with_decision(
        db_session,
        redis_client,
        PlanDecisionOption.ACCEPT_DEFAULT,
    )

    assert _plan_accepted(result)
    await db_session.refresh(node_log)
    assert node_log.pending_plan_text == "1. Сделать X"
    assert node_log.pending_options == DEFAULT_PLAN_OPTIONS
    assert node_log.status is NodeLogStatus.SUCCESS
    await db_session.refresh(task)
    # ACCEPT_DEFAULT (раздел 9.3): "подтверждать каждое действие" -> default.
    assert task.current_permission_mode is PermissionMode.DEFAULT


class TestPlanRevise:
    """
    Раздел 9.3: «Доработать план» — отказ с непустым фидбеком, планирование продолжается.
    """

    @pytest.mark.parametrize(
        ("feedback_text", "message"),
        [
            (None, PLAN_REVISE_DENIED),
            ("   ", PLAN_REVISE_DENIED),
            ("добавь обработку ошибок", f"{PLAN_REVISE_DENIED}: добавь обработку ошибок"),
        ],
        ids=["no_comment", "blank_comment", "with_comment"],
    )
    async def test_denial(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        feedback_text: str | None,
        message: str,
    ) -> None:
        _, node_log, result = await _review_plan_with_decision(
            db_session,
            redis_client,
            encode_decision(PlanDecisionOption.REVISE, feedback_text=feedback_text),
        )

        assert isinstance(result, PermissionResultDeny)
        assert result.message == message
        assert result.interrupt is False
        await db_session.refresh(node_log)
        assert node_log.status is NodeLogStatus.RUNNING


async def test_unrelated_task_signal_does_not_reject_pending_plan(
    db_session: AsyncSession,
    redis_client: Redis,
) -> None:
    """Свободный промт, поставленный в очередь во время ревью плана, будит
    тот же канал задачи — план от этого не должен отклоняться."""
    task, node_log = await _make_task_with_running_node_log(db_session)
    context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db_session),
        redis_client=redis_client,
        decision_wait_timeout_seconds=5.0,
    )

    async def _queue_prompt_then_decide() -> None:
        await asyncio.sleep(0.1)
        await publish_task_signal(redis_client, task.id)
        await asyncio.sleep(0.2)
        node_log.user_input_text = PlanDecisionOption.ACCEPT_DEFAULT
        await db_session.commit()
        await publish_task_signal(redis_client, task.id)

    resolver = asyncio.create_task(_queue_prompt_then_decide())
    try:
        result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)
    finally:
        await resolver

    assert _plan_accepted(result)


class TestDecisionWait:
    async def test_answer_during_status_change(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Ответ, записанный, пока задача переходит в ожидание и рассылаются
        push-уведомления, будит callback, хотя ожидание ещё не началось.
        """
        task, node_log = await _make_task_with_running_node_log(db_session)
        context = ActiveNodeContext(
            node_log_id=node_log.id,
            task_id=task.id,
            plan_mode=True,
        )
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=1.0,
        )

        async def user_answers_during_status_change(*_args: object, **_kwargs: object) -> None:
            decision_id = node_log.pending_decision_id
            assert decision_id is not None
            await record_user_decision(
                db_session,
                task=task,
                node_log_id=node_log.id,
                decision_id=uuid.UUID(decision_id),
                option_id=PlanDecisionOption.ACCEPT_DEFAULT,
                feedback_text=None,
                redis_client=redis_client,
            )

        monkeypatch.setattr(
            "services.plan_mode.enter_decision_status",
            user_answers_during_status_change,
        )

        result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

        assert _plan_accepted(result)


async def test_callback_denies_on_timeout_without_resolution(
    db_session: AsyncSession,
    redis_client: Redis,
) -> None:
    task, node_log = await _make_task_with_running_node_log(db_session)
    context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
    callback = build_can_use_tool_callback(
        context=context,
        session_factory=_non_closing_session_factory(db_session),
        redis_client=redis_client,
        decision_wait_timeout_seconds=0.2,
    )

    result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

    assert result.behavior == "deny"


def _question(text: str, *labels: str) -> dict[str, object]:
    """Вопрос в формате SDK `AskUserQuestion`."""
    return {
        "question": text,
        "header": "Вопрос",
        "options": [{"label": label, "description": ""} for label in labels],
        "multiSelect": False,
    }


def _answering(
    db_session: AsyncSession,
    node_log: NodeLog,
    resolutions: list[str],
    seen: list[tuple[str | None, object]] | None = None,
) -> Callable[..., Awaitable[bool]]:
    """Подмена ожидания сигнала: пользователь отвечает по очереди."""
    remaining = list(resolutions)

    async def user_answers(*_args: object, **_kwargs: object) -> bool:
        await db_session.refresh(node_log)
        if seen is not None:
            seen.append((node_log.pending_question, node_log.pending_options))
        node_log.user_input_text = remaining.pop(0)
        await db_session.commit()
        return True

    return user_answers


def _callback(
    db_session: AsyncSession,
    task: Task,
    node_log: NodeLog,
    *,
    auto_accept_plan: bool = False,
    plan_mode: bool = False,
    output_length: Callable[[], int] | None = None,
) -> CanUseTool:
    callback = build_can_use_tool_callback(
        context=ActiveNodeContext(
            node_log_id=node_log.id,
            task_id=task.id,
            plan_mode=plan_mode,
            output_length=output_length,
        ),
        session_factory=_non_closing_session_factory(db_session),
        redis_client=Redis(),
        decision_wait_timeout_seconds=5.0,
    )

    async def call(
        tool_name: str, tool_input: dict[str, object], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        task.auto_accept_plan = auto_accept_plan
        await db_session.flush()
        return await callback(tool_name, tool_input, context)

    return call


class TestDecisionOutputOffset:
    """Раздел 15.2: решение в ленте стоит там, где агент его запросил."""

    @pytest.mark.parametrize(
        ("tool_name", "tool_input", "auto_accept_plan"),
        [
            ("AskUserQuestion", {"questions": [_question("Какую базу?", "main", "dev")]}, False),
            ("ExitPlanMode", {"plan": "1. Сделать X"}, True),
        ],
        ids=["question", "plan_auto_accept"],
    )
    @pytest.mark.parametrize(("output_length", "offset"), [(42, 42), (None, None)])
    async def test_offset_recorded(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tool_name: str,
        tool_input: dict[str, object],
        auto_accept_plan: bool,
        output_length: int | None,
        offset: int | None,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        patch_plan_mode_signals(monkeypatch, _answering(db_session, node_log, ["1"]))
        callback = _callback(
            db_session,
            task,
            node_log,
            auto_accept_plan=auto_accept_plan,
            plan_mode=tool_name == "ExitPlanMode",
            output_length=None if output_length is None else lambda: output_length,
        )

        await callback(tool_name, tool_input, _TEST_TOOL_CONTEXT)

        await db_session.refresh(node_log)
        assert node_log.decision_output_offset == offset


class TestAskUserQuestion:
    async def test_previous_question_can_be_answered_again(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        seen: list[tuple[str | None, object]] = []
        answer = _answering(
            db_session,
            node_log,
            [
                "0",
                PREVIOUS_QUESTION_OPTION,
                "1",
                encode_decision(CUSTOM_ANSWER_OPTION, feedback_text="Redis"),
            ],
            seen,
        )
        checkpoints = []

        async def capture_checkpoint(**_kwargs: object) -> bool:
            result = await answer()
            checkpoints.append(node_log.decision_checkpoint)
            return result

        patch_plan_mode_signals(monkeypatch, capture_checkpoint)
        questions = [
            _question("Какую базу?", "main", "dev"),
            _question("Какой кеш?", "нет", "memcached"),
        ]

        result = await _callback(db_session, task, node_log)(
            "AskUserQuestion",
            {"questions": questions},
            _TEST_TOOL_CONTEXT,
        )

        assert isinstance(result, PermissionResultAllow)
        assert result.updated_input == {
            "questions": questions,
            "answers": {"Какую базу?": "dev", "Какой кеш?": "Redis"},
        }
        first = ("Какую базу?", [{"id": "0", "label": "main"}, {"id": "1", "label": "dev"}])
        second = (
            "Какой кеш?",
            [
                {"id": "0", "label": "нет"},
                {"id": "1", "label": "memcached"},
                {"id": PREVIOUS_QUESTION_OPTION, "label": "Назад"},
            ],
        )
        assert seen == [first, second, first, second]
        second_checkpoint = checkpoints[1]
        assert second_checkpoint is not None
        assert second_checkpoint["resume_status"] == TaskStatus.IN_PROGRESS
        assert second_checkpoint["questionnaire"] == {
            "questions": questions,
            "index": 1,
            "answers": {"Какую базу?": "main"},
        }
        await db_session.refresh(node_log)
        # Ответ получен — запись снова выполняется, виджет больше не показывается.
        assert node_log.status is NodeLogStatus.RUNNING
        assert node_log.user_input_text == "Какую базу?: dev\nКакой кеш?: Redis"

    @pytest.mark.parametrize(
        ("resolution", "answer"),
        [
            ("0", "Да"),
            (encode_decision("0", feedback_text="но без миграций"), "Да. но без миграций"),
            (encode_decision(CUSTOM_ANSWER_OPTION, feedback_text="Позже"), "Позже"),
        ],
        ids=["option", "option_with_comment", "custom"],
    )
    def test_answer_from_resolution(self, resolution: str, answer: str) -> None:
        options = [{"id": "0", "label": "Да"}, {"id": "1", "label": "Нет"}]
        assert answer_from_resolution(resolution, options) == answer

    async def test_previous_answer_not_reused(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
    ) -> None:
        """Ответ на прошлый вопрос той же записи не принимается за новый."""
        task, node_log = await _make_task_with_running_node_log(db_session)
        node_log.user_input_text = "0"
        await db_session.flush()
        callback = build_can_use_tool_callback(
            context=ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True),
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=0.3,
        )

        async def unrelated_signal() -> None:
            await asyncio.sleep(0.1)
            await publish_task_signal(redis_client, task.id)

        signaller = asyncio.create_task(unrelated_signal())
        try:
            result = await callback(
                "AskUserQuestion",
                {"questions": [_question("Ещё?", "Да", "Нет")]},
                _TEST_TOOL_CONTEXT,
            )
        finally:
            await signaller

        assert result.behavior == "deny"

    async def test_without_questions_denied(self, db_session: AsyncSession) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)

        result = await _callback(db_session, task, node_log)(
            "AskUserQuestion",
            {"questions": []},
            _TEST_TOOL_CONTEXT,
        )

        assert result.behavior == "deny"


class TestOtherTools:
    @pytest.mark.parametrize(
        ("tool_name", "behavior"),
        [
            ("mcp__tracker-git__readiness", "allow"),
            ("mcp__tracker-tests__profiles", "allow"),
            ("mcp__tracker-git__fetch", "deny"),
            ("mcp__tracker-git__push", "deny"),
            ("mcp__tracker-git__ensure_merge_request", "deny"),
            ("mcp__tracker-tests__run_check", "allow"),
            ("mcp__tracker-tests__run_command", "allow"),
            ("mcp__tracker-tests__prepare_environment", "allow"),
            ("mcp__tracker-tests__cleanup_environment", "allow"),
            ("mcp__unknown__readiness", "deny"),
            ("mcp__tracker-tests__profiles_extra", "deny"),
        ],
    )
    async def test_plan_mcp_permissions(
        self,
        db_session: AsyncSession,
        tool_name: str,
        behavior: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        patch_plan_mode_signals(monkeypatch, _answering(db_session, node_log, ["deny"]))
        task.current_permission_mode = PermissionMode.DEFAULT
        result = await _callback(db_session, task, node_log, plan_mode=True)(
            tool_name, {}, _TEST_TOOL_CONTEXT
        )
        assert result.behavior == behavior
        if behavior == "deny":
            assert isinstance(result, PermissionResultDeny)
            decision = plan_tool_permission(tool_name, {})
            assert result.message == (
                TOOL_DENIED_BY_USER if decision.requires_approval else decision.message
            )

    @pytest.mark.parametrize("answer", ["allow", "deny"])
    async def test_research_tool_approval(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, answer: str
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        patch_plan_mode_signals(monkeypatch, _answering(db_session, node_log, [answer]))
        result = await _callback(db_session, task, node_log, plan_mode=True)(
            "Bash", {"command": "new-diagnostic-tool --inspect"}, _TEST_TOOL_CONTEXT
        )
        assert result.behavior == answer
        await db_session.refresh(node_log)
        assert "new-diagnostic-tool" in (node_log.pending_question or "")

    async def test_writes_denied_in_plan_mode(self, db_session: AsyncSession) -> None:
        """Раздел 9.1: в режиме планирования агент не меняет файлы."""
        task, node_log = await _make_task_with_running_node_log(db_session)

        result = await _callback(db_session, task, node_log, plan_mode=True)(
            "Write",
            {"file_path": "a.py", "content": "x"},
            _TEST_TOOL_CONTEXT,
        )

        assert isinstance(result, PermissionResultDeny)
        assert result.message == PLAN_MODE_WRITE_DENIED

    @pytest.mark.parametrize("mode", [None, PermissionMode.ACCEPT_EDITS], ids=["start", "auto"])
    async def test_autonomous_modes_allow(
        self,
        db_session: AsyncSession,
        mode: PermissionMode | None,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        task.current_permission_mode = mode
        await db_session.flush()

        result = await _callback(db_session, task, node_log)(
            "Bash",
            {"command": "rm -rf build"},
            _TEST_TOOL_CONTEXT,
        )

        assert result.behavior == "allow"

    @pytest.mark.parametrize(
        ("resolution", "behavior"),
        [(TOOL_APPROVAL_ALLOW, "allow"), (TOOL_APPROVAL_DENY, "deny")],
        ids=["allowed", "denied"],
    )
    @pytest.mark.parametrize(
        "tool_name", ["Bash", "mcp__tracker-git__readiness", "mcp__tracker-tests__profiles"]
    )
    async def test_default_mode_asks_user(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tool_name: str,
        resolution: str,
        behavior: str,
    ) -> None:
        """Раздел 9.3: «подтверждать каждое действие» — через виджет выбора."""
        task, node_log = await _make_task_with_running_node_log(db_session)
        task.current_permission_mode = PermissionMode.DEFAULT
        await db_session.flush()
        seen: list[tuple[str | None, object]] = []
        patch_plan_mode_signals(
            monkeypatch,
            _answering(db_session, node_log, [resolution], seen),
        )

        result = await _callback(db_session, task, node_log)(
            tool_name,
            {"command": "rm -rf build"},
            _TEST_TOOL_CONTEXT,
        )

        assert result.behavior == behavior
        assert seen == [(f"Агент хочет выполнить {tool_name}: rm -rf build", TOOL_APPROVAL_OPTIONS)]


class TestPlanAcceptanceMode:
    """
    Раздел 9.3: принятый план завершает ход ноды `plan_prompt` без изменений.
    """

    @pytest.mark.parametrize(
        ("option", "mode"),
        [
            (PlanDecisionOption.ACCEPT_AUTO, PermissionMode.ACCEPT_EDITS),
            (PlanDecisionOption.ACCEPT_DEFAULT, PermissionMode.DEFAULT),
        ],
        ids=["auto", "confirm_each"],
    )
    async def test_accept_ends_turn(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        option: str,
        mode: PermissionMode,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
        patch_plan_mode_signals(
            monkeypatch,
            _answering(db_session, node_log, [option]),
        )
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=Redis(),
        )

        result = await callback("ExitPlanMode", {"plan": "p"}, _TEST_TOOL_CONTEXT)

        assert _plan_accepted(result)
        assert (context.plan_mode, context.plan_accepted) == (False, True)
        await db_session.refresh(task)
        assert task.current_permission_mode is mode

    async def test_auto_accept_ends_turn(self, db_session: AsyncSession) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)

        result = await _callback(db_session, task, node_log, auto_accept_plan=True, plan_mode=True)(
            "ExitPlanMode",
            {"plan": "p"},
            _TEST_TOOL_CONTEXT,
        )

        assert _plan_accepted(result)
        await db_session.refresh(task)
        assert task.current_permission_mode is PermissionMode.ACCEPT_EDITS

    @pytest.mark.parametrize(
        "tool_name",
        [
            "Write",
            "Bash",
            "ExitPlanMode",
            "AskUserQuestion",
            "mcp__tracker-git__readiness",
            "mcp__tracker-tests__profiles",
        ],
    )
    async def test_tools_denied_after_accept(
        self,
        db_session: AsyncSession,
        tool_name: str,
    ) -> None:
        """
        Ход дописывается без изменений и без ожидания решения: запись плана — `success`.
        """
        task, node_log = await _make_task_with_running_node_log(db_session)
        task.current_permission_mode = PermissionMode.DEFAULT
        callback = _callback(db_session, task, node_log, auto_accept_plan=True, plan_mode=True)
        await callback("ExitPlanMode", {"plan": "p"}, _TEST_TOOL_CONTEXT)

        result = await callback(
            tool_name,
            {"command": "ls", "questions": [_question("Какую базу?", "main", "dev")]},
            _TEST_TOOL_CONTEXT,
        )

        assert isinstance(result, PermissionResultDeny)
        assert (result.message, result.interrupt) == (PLAN_ACCEPTED_TOOL_DENIED, False)
        await db_session.refresh(node_log)
        assert node_log.status is NodeLogStatus.SUCCESS
        assert node_log.user_input_text == PlanDecisionOption.ACCEPT_AUTO

    def test_activate_resets_acceptance(self) -> None:
        context = ActiveNodeContext(plan_accepted=True)

        context.activate(node_log_id=uuid.uuid4(), task_id=uuid.uuid4())

        assert context.plan_accepted is False


class TestContextOnlyTurn:
    """Раздел 6.7: ход с саммари родителя только передаёт контекст."""

    @pytest.mark.parametrize(
        "tool_name",
        [
            "Write",
            "Bash",
            "ExitPlanMode",
            "AskUserQuestion",
            "mcp__tracker-git__readiness",
            "mcp__tracker-tests__profiles",
        ],
    )
    async def test_tools_denied(self, db_session: AsyncSession, tool_name: str) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        context = ActiveNodeContext()
        context.activate(node_log_id=node_log.id, task_id=task.id, context_only=True)
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=Redis(),
        )

        result = await callback(tool_name, {"command": "ls", "plan": "p"}, _TEST_TOOL_CONTEXT)

        assert isinstance(result, PermissionResultDeny)
        assert (result.message, result.interrupt) == (CONTEXT_ONLY_TOOL_DENIED, False)
        await db_session.refresh(node_log)
        assert node_log.status is NodeLogStatus.RUNNING

    def test_next_turn_resets_it(self) -> None:
        context = ActiveNodeContext(context_only=True)

        context.activate(node_log_id=uuid.uuid4(), task_id=uuid.uuid4())

        assert context.context_only is False


def _plan_accepted(result: object) -> bool:
    return isinstance(result, PermissionResultDeny) and result.message == PLAN_ACCEPTED_MESSAGE


async def _status_of(db_session: AsyncSession, task: Task) -> TaskStatus:
    await db_session.refresh(task)
    return task.status


class TestDecisionStatus:
    """
    Раздел 14.3: на время ожидания решения — статус ожидания, затем возврат.
    """

    @pytest.mark.parametrize(
        ("tool_name", "tool_input", "start_status", "awaiting_status", "answer"),
        [
            (
                "ExitPlanMode",
                {"plan": "1. Сделать X"},
                TaskStatus.IN_PROGRESS,
                TaskStatus.PLAN_REVIEW,
                PlanDecisionOption.ACCEPT_DEFAULT,
            ),
            (
                "AskUserQuestion",
                {"questions": [_question("Какую базу?", "main", "dev")]},
                TaskStatus.PAUSED,
                TaskStatus.AWAITING_INPUT,
                "0",
            ),
        ],
        ids=["plan_from_in_progress", "question_from_paused"],
    )
    async def test_round_trip(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        tool_name: str,
        tool_input: dict[str, object],
        start_status: TaskStatus,
        awaiting_status: TaskStatus,
        answer: str,
    ) -> None:
        events: list[NotificationEvent] = []

        async def capture_notification(
            _db: AsyncSession,
            *,
            event: NotificationEvent,
            **_: object,
        ) -> None:
            events.append(event)

        monkeypatch.setattr("services.task_status.notify_task_event", capture_notification)
        task, node_log = await _make_task_with_running_node_log(db_session, status=start_status)
        callback = build_can_use_tool_callback(
            context=ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True),
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=5.0,
        )

        published_statuses: list[TaskStatus] = []

        def observe_commit(_session: object) -> None:
            if (
                node_log.status is NodeLogStatus.AWAITING_DECISION
                and node_log.user_input_text is None
            ):
                published_statuses.append(task.status)

        sa.event.listen(db_session.sync_session, "after_commit", observe_commit)

        statuses_while_waiting: list[TaskStatus] = []

        async def user_answers(*_args: object, **_kwargs: object) -> bool:
            # Ожидание сигнала начинается только после перехода в ожидание.
            statuses_while_waiting.append(await _status_of(db_session, task))
            node_log.user_input_text = answer
            await db_session.commit()
            return True

        patch_plan_mode_signals(monkeypatch, user_answers)

        try:
            result = await callback(tool_name, tool_input, _TEST_TOOL_CONTEXT)
        finally:
            sa.event.remove(db_session.sync_session, "after_commit", observe_commit)

        assert published_statuses == [awaiting_status]

        if tool_name == "ExitPlanMode":
            assert _plan_accepted(result)
        else:
            assert result.behavior == "allow"
        assert statuses_while_waiting == [awaiting_status]
        assert await _status_of(db_session, task) is start_status
        expected_events = [NotificationEvent.AWAITING_DECISION]
        if start_status is TaskStatus.PAUSED:
            expected_events.append(NotificationEvent.PAUSED)
        assert events == expected_events

    async def test_cancelled_wait_restores_status(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Таймаут ноды или «Остановить» отменяют ход, пока ждётся решение."""
        task, node_log = await _make_task_with_running_node_log(db_session)
        callback = build_can_use_tool_callback(
            context=ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True),
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
        )
        waiting_started = asyncio.Event()

        async def wait_forever(*_args: object, **_kwargs: object) -> bool:
            waiting_started.set()
            await asyncio.Event().wait()
            return False

        patch_plan_mode_signals(monkeypatch, wait_forever)

        async def agent_exits_plan_mode() -> object:
            return await callback("ExitPlanMode", {"plan": "p"}, _TEST_TOOL_CONTEXT)

        waiting = asyncio.create_task(agent_exits_plan_mode())
        await asyncio.wait_for(waiting_started.wait(), timeout=5)
        assert await _status_of(db_session, task) is TaskStatus.PLAN_REVIEW
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        assert await _status_of(db_session, task) is TaskStatus.IN_PROGRESS

    async def test_rebase_conflict_kept(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(
            db_session,
            status=TaskStatus.REBASE_CONFLICT,
        )
        callback = build_can_use_tool_callback(
            context=ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True),
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=0.2,
        )

        result = await callback(
            "AskUserQuestion",
            {"questions": [_question("?", "Да", "Нет")]},
            _TEST_TOOL_CONTEXT,
        )

        assert result.behavior == "deny"
        assert await _status_of(db_session, task) is TaskStatus.REBASE_CONFLICT

    async def test_auto_accept_keeps_status(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
    ) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        task.auto_accept_plan = True
        await db_session.flush()
        callback = build_can_use_tool_callback(
            context=ActiveNodeContext(
                node_log_id=node_log.id,
                task_id=task.id,
                plan_mode=True,
            ),
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
        )

        result = await callback("ExitPlanMode", {"plan": "p"}, _TEST_TOOL_CONTEXT)

        assert _plan_accepted(result)
        assert await _status_of(db_session, task) is TaskStatus.IN_PROGRESS


class TestCancelDecisionWait:
    async def test_restores_status_before_returning(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Воркер прерывает ход (таймаут ноды): ожидание в задаче-обработчике
        SDK снимается, и статус возвращён к моменту, когда воркер продолжит.
        """
        task, node_log = await _make_task_with_running_node_log(db_session)
        context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
        )
        waiting_started = asyncio.Event()

        async def wait_forever(*_args: object, **_kwargs: object) -> bool:
            waiting_started.set()
            await asyncio.Event().wait()
            return False

        patch_plan_mode_signals(monkeypatch, wait_forever)

        async def sdk_handler() -> object:
            return await callback("ExitPlanMode", {"plan": "p"}, _TEST_TOOL_CONTEXT)

        handler = asyncio.create_task(sdk_handler())
        await asyncio.wait_for(waiting_started.wait(), timeout=5)

        await context.cancel_decision_wait()

        assert handler.cancelled()
        assert await _status_of(db_session, task) is TaskStatus.IN_PROGRESS

    async def test_nothing_to_cancel(self) -> None:
        await ActiveNodeContext().cancel_decision_wait()

    async def test_cancel_during_status_change(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Ход прерван, пока после перехода в `plan_review` отправляется
        уведомление, — ожидание ещё не началось, но статус всё равно возвращён."""
        task, node_log = await _make_task_with_running_node_log(db_session)
        context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
        )
        notifying = asyncio.Event()

        async def slow_notification(*_args: object, **_kwargs: object) -> None:
            notifying.set()
            await asyncio.Event().wait()

        monkeypatch.setattr("services.task_status.notify_task_event", slow_notification)

        async def sdk_handler() -> object:
            return await callback("ExitPlanMode", {"plan": "p"}, _TEST_TOOL_CONTEXT)

        handler = asyncio.create_task(sdk_handler())
        await asyncio.wait_for(notifying.wait(), timeout=5)
        monkeypatch.undo()

        await context.cancel_decision_wait()

        assert handler.cancelled()
        assert await _status_of(db_session, task) is TaskStatus.IN_PROGRESS


class TestPlanAcceptedInRun:
    """`plan_accepted_in_run`: на нём держится отказ повторного окна плана."""

    async def test_no_plan_node_log_means_not_accepted(self, db_session: AsyncSession) -> None:
        task, _ = await _make_task_with_running_node_log(db_session)

        assert await plan_accepted_in_run(db_session, task.id) is False

    async def test_successful_plan_node_counts(self, db_session: AsyncSession) -> None:
        task, _ = await _make_task_with_running_node_log(db_session)
        await _accepted_plan_log(db_session, task)

        assert await plan_accepted_in_run(db_session, task.id) is True

    async def test_plan_of_another_task_does_not_count(self, db_session: AsyncSession) -> None:
        task, _ = await _make_task_with_running_node_log(db_session)
        other, _ = await _make_task_with_running_node_log(db_session)
        await _accepted_plan_log(db_session, other)

        assert await plan_accepted_in_run(db_session, task.id) is False

    async def test_plan_not_accepted_yet_does_not_count(self, db_session: AsyncSession) -> None:
        task, node_log = await _make_task_with_running_node_log(db_session)
        await _accepted_plan_log(db_session, task)
        await db_session.execute(
            sa.update(NodeLog)
            .where(NodeLog.task_id == task.id, NodeLog.node_id.is_not(None))
            .values(status=NodeLogStatus.RUNNING)
        )
        await db_session.flush()

        assert await plan_accepted_in_run(db_session, task.id) is False

    @pytest.mark.parametrize("manually", [True, False])
    async def test_reset_of_the_run_forgets_the_old_plan(
        self, db_session: AsyncSession, manually: bool
    ) -> None:
        task, _ = await _make_task_with_running_node_log(db_session)
        plan = await _accepted_plan_log(db_session, task)
        if manually:
            plan.trigger_type = NodeLogTriggerType.FREEFORM_MANUAL
            plan.node_id = None
        task.reset_at = datetime.now(UTC) + timedelta(minutes=1)
        await db_session.flush()

        assert await plan_accepted_in_run(db_session, task.id) is False

    async def test_manual_revision_is_not_acceptance(self, db_session: AsyncSession) -> None:
        task, log = await _make_task_with_running_node_log(db_session)
        log.trigger_type = NodeLogTriggerType.FREEFORM_MANUAL
        log.status = NodeLogStatus.SUCCESS
        log.pending_plan_text = "План на доработке"
        log.user_input_text = encode_decision(PlanDecisionOption.REVISE, feedback_text="Уточни")
        await db_session.flush()

        assert await plan_accepted_in_run(db_session, task.id) is False


class TestPlanPermissions:
    @pytest.mark.parametrize("existing_answer", [None, PlanDecisionOption.REVISE])
    async def test_enable_auto_accept(
        self,
        *,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        existing_answer: str | None,
    ) -> None:

        task, node_log = await _make_task_with_running_node_log(db_session)
        context = ActiveNodeContext(node_log_id=node_log.id, task_id=task.id, plan_mode=True)
        callback = build_can_use_tool_callback(
            context=context,
            session_factory=_non_closing_session_factory(db_session),
            redis_client=redis_client,
            decision_wait_timeout_seconds=1,
        )

        async def enable_auto_accept(**_kwargs: object) -> bool:
            node_log.user_input_text = existing_answer
            await db_session.flush()
            await update_task(db_session, task=task, changes={"auto_accept_plan": True})
            return True

        patch_plan_mode_signals(monkeypatch, enable_auto_accept)
        result = await callback("ExitPlanMode", {"plan": "1. Сделать X"}, _TEST_TOOL_CONTEXT)

        assert _plan_accepted(result) is (existing_answer is None)
        await db_session.refresh(node_log)
        assert node_log.user_input_text == (existing_answer or PlanDecisionOption.ACCEPT_AUTO)
