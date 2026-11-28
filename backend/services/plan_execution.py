"""Сохраняемые этапы планирования и реализации одной ноды."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from db.models.enums import NodeLogStatus, PermissionMode
from db.models.logs import NodeLog

PLAN_RESULT_PROTOCOL = "tracker-plan-result-v1"
PLAN_RESULT_COMPLETED = "completed"
MAX_PLAN_SUMMARY_CHARS = 20_000


class PlanImplementationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol: Literal["tracker-plan-result-v1"]
    status: Literal["completed", "blocked", "needs_input"]
    summary: Annotated[
        str,
        StringConstraints(strip_whitespace=True),
        Field(min_length=1, max_length=MAX_PLAN_SUMMARY_CHARS),
    ]


PLAN_PLANNING = "planning"
PLAN_ACCEPTED = "accepted"
PLAN_IMPLEMENTING = "implementing"
PLAN_COMPLETE = "complete"


def accept_plan_execution(log: NodeLog, *, mode: PermissionMode) -> None:
    """
    Принятие плана ещё не завершает ноду, которой предстоит реализация.
    """
    if log.plan_execution is None:
        return
    log.plan_execution = {
        "phase": PLAN_ACCEPTED,
        "plan": log.pending_plan_text,
        "permission_mode": mode.value,
    }
    log.status = NodeLogStatus.RUNNING
    log.finished_at = None


def implementation_prompt(plan: str, *, recovery_notice: str | None = None) -> str:
    prompt = (
        "План уже принят. Перейди к его реализации сейчас, в рамках текущей задачи. "
        "Не запрашивай принятие этого плана повторно и не переходи к следующему шагу "
        "пайплайна. Сначала проверь текущее состояние файлов: предыдущая попытка могла "
        "выполнить часть работы. Продолжи незавершённое, не повторяя уже выполненные "
        "неидемпотентные действия. Выполни необходимые проверки доступными средствами. "
        "При блокере укажи его явно; не утверждай, что работа выполнена. "
        "Последний ответ должен быть только JSON-объектом без Markdown и пояснений: "
        f'{{"protocol":"{PLAN_RESULT_PROTOCOL}","status":"{PLAN_RESULT_COMPLETED}",'
        '"summary":"Итог на русском"}. '
        "Выбери один status: completed — план реализован и необходимые проверки выполнены; "
        "blocked — продолжение невозможно из-за блокера; needs_input — требуется решение "
        "пользователя. Нельзя сообщать completed при незавершённой работе или блокере. "
        "Промежуточные сообщения и вопросы разрешены; summary итогового JSON — на русском."
        "\n\nПринятый план:\n" + plan
    )
    return prompt + ("\n\n" + recovery_notice if recovery_notice else "")
