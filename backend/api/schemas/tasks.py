"""
Задачи: создание, карточка, ноды, история, решения, ручные запросы,
артефакты (раздел 2.3, 7, 8, 9.6, 13, 14.3).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from db.models.enums import (
    LibraryPromptRunStatus,
    LlmSwitchReason,
    ManualRequestStatus,
    ManualRequestType,
    MergeStatus,
    NodeLogStatus,
    NodeLogTriggerType,
    NodeType,
    PermissionMode,
    ReasoningEffort,
    RemoteControlStatus,
    RepositoryRole,
    TaskSessionEventKind,
    TaskStatus,
)
from db.models.tasks import MAX_QUEUE_PRIORITY, MIN_QUEUE_PRIORITY
from services.token_usage_types import TokenUsageSummary, with_text_cost

# Описание сохраняется без пробелов и переводов строк по краям (раздел 15.2).
TaskDescription = Annotated[str, AfterValidator(str.strip)]


class AwaitingDecisionCountResponse(BaseModel):
    """Раздел 18.3: счётчик задач, ожидающих решения, в постоянной навигации."""

    count: int


class TaskRepositoryAttachRequest(BaseModel):
    """Раздел 1.2 (сценарий 1): репозиторий задачи и его роль."""

    repository_id: uuid.UUID
    role: RepositoryRole
    # Не задана — ветка по умолчанию репозитория (`repositories.default_branch`).
    base_branch: str | None = None


class TaskRepositoryUpdateRequest(BaseModel):
    """Базовая ветка ещё не запущенного репозитория задачи."""

    base_branch: str


class TaskRepositoriesAddRequest(BaseModel):
    """Раздел 3.2: репозитории, добавляемые к уже созданной задаче."""

    repositories: list[TaskRepositoryAttachRequest] = Field(min_length=1)


class TaskDuplicateRequest(BaseModel):
    """Раздел 14.2 «Дублировать задачу»: форма создания с новым кодом."""

    code: str
    title: str
    description: TaskDescription
    guide_url: str | None = None
    llm_account_id: uuid.UUID | None = None
    repositories: list[TaskRepositoryAttachRequest] = []


class TaskCreateRequest(TaskDuplicateRequest):
    parent_task_id: uuid.UUID | None = None
    use_parent_summary: bool = False
    # Раздел 15.6: задача заполнена из Jira — ссылка и вложения берутся по ключу.
    jira_issue_key: str | None = None
    # Раздел 15.7: настройки категории копируются в новую задачу.
    category_id: uuid.UUID | None = None


class TaskUpdateRequest(BaseModel):
    """Поля задачи, редактируемые после создания (раздел 12.1, 14.2).

    ``auto_accept_plan`` меняется в любой момент до `done` (раздел 15.2),
    ``queue_priority`` и ``occupies_slot`` — в любом статусе (раздел 14.4),
    ``category_id`` — тоже (раздел 15.7);
    остальные — только пока задача в статусе до запуска.
    """

    title: str | None = None
    description: TaskDescription | None = None
    guide_url: str | None = None
    llm_account_id: uuid.UUID | None = None
    auto_start_enabled: bool | None = None
    scheduled_start_at: datetime | None = None
    auto_accept_plan: bool | None = None
    # Раздел 14.4: меняются в любом статусе — управление прогоном, а не поля задачи.
    queue_priority: int | None = Field(None, ge=MIN_QUEUE_PRIORITY, le=MAX_QUEUE_PRIORITY)
    occupies_slot: bool | None = None
    # Раздел 15.7: в любом статусе; null — без категории.
    category_id: uuid.UUID | None = None


class TaskRepositoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    role: RepositoryRole
    branch_name: str
    base_branch: str
    pushed_at: datetime | None
    merge_status: MergeStatus
    rebase_requested_at: datetime | None
    # Раздел 3.2: `None` — привязку добавили, клона ещё нет.
    cloned_at: datetime | None


class TaskListItemResponse(BaseModel):
    """
    Задача в списках (дашборд, активные сессии): без `description_html` — HTML
    описания из Jira велик и нужен только странице одной задачи.
    """

    model_config = ConfigDict(from_attributes=True)

    manual_requests_closed: bool = False
    id: uuid.UUID
    code: str
    title: str
    description: str
    guide_url: str | None
    jira_issue_url: str | None = None
    status: TaskStatus
    pipeline_id: uuid.UUID | None
    llm_account_id: uuid.UUID | None
    current_llm_account_id: uuid.UUID | None
    parent_task_id: uuid.UUID | None
    use_parent_summary: bool
    session_id: str | None
    current_permission_mode: PermissionMode | None
    auto_accept_plan: bool
    remote_control_status: RemoteControlStatus
    scheduled_start_at: datetime | None
    auto_start_enabled: bool
    last_failed_order_index: int | None
    # Раздел 19.7: ожидание сброса лимита LLM-аккаунтов (`awaiting_limit`).
    limit_wait_from_status: TaskStatus | None = None
    limit_wait_until: datetime | None = None
    repo_cleaned_at: datetime | None
    # Раздел 14.2: завершение прогона и архив.
    finished_at: datetime | None = None
    archived_at: datetime | None = None
    archived_from_status: TaskStatus | None = None
    # Раздел 6.4, 14.3: история сессии и артефакты удалены по сроку хранения.
    session_cleaned_at: datetime | None = None
    artifacts_cleaned_at: datetime | None = None
    queue_priority: int
    ready_at: datetime | None
    occupies_slot: bool
    launched_manually: bool
    # Раздел 14.4: воркер ведёт чат в `refining` — ввод ждёт окончания ответа.
    chat_active: bool = False
    # Раздел 14.4: место в очереди автора (с 1) у задачи в `ready`/`night_worker`.
    queue_position: int | None = None
    category_id: uuid.UUID | None = None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class TaskResponse(TaskListItemResponse):
    """
    Одна задача: к полям списка добавлен HTML описания из Jira.
    """

    # Раздел 15.6: HTML описания из Jira — только для показа.
    description_html: str | None = None


class TaskStatusChangeRequest(BaseModel):
    """Раздел 14.1: ручная смена статуса — только в статус до запуска."""

    to_status: TaskStatus


class LlmLimitResponse(BaseModel):
    """Раздел 15.2: ближайший сброс, которого ждут задачи пользователя; None — ожидания нет."""

    wait_until: datetime | None


class QueueSummaryResponse(BaseModel):
    """Раздел 15.1: слоты пользователя над списком задач дашборда."""

    max_parallel_tasks: int
    occupied: int
    ready: int
    night_worker: int


class BindPipelineRequest(BaseModel):
    pipeline_id: uuid.UUID
    # Раздел 13.1: чекбоксы, снятые при выборе пайплайна; `None` — по
    # умолчанию выключены ноды с `is_skipped`.
    disabled_node_ids: list[uuid.UUID] | None = None


class NodeDependentResponse(BaseModel):
    """Раздел 13.3, 15.2: нода, которая берёт вывод у отключаемой."""

    model_config = ConfigDict(from_attributes=True)

    node_id: uuid.UUID
    name: str


class PipelineDependentsRequest(BaseModel):
    node_id: uuid.UUID
    enabled_node_ids: list[uuid.UUID]


class TaskSessionEventResponse(BaseModel):
    """
    Раздел 15.2: сброс контекста или начало новой сессии — реплика ленты чата.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: TaskSessionEventKind
    created_at: datetime


class NodeLogResponse(BaseModel):
    token_usage: TokenUsageSummary | None = None
    activity_expected_events: int | None = None
    model_config = ConfigDict(from_attributes=True)

    command_name: str | None = None
    command_revision: int | None = None
    id: uuid.UUID
    node_id: uuid.UUID | None
    trigger_type: NodeLogTriggerType
    attempt_number: int
    rendered_prompt: str | None
    llm_output_text: str | None
    user_input_text: str | None
    decision_output_offset: int | None
    script_stdout: str | None
    script_exit_code: int | None
    error_message: str | None
    llm_account_id: uuid.UUID | None
    llm_model: str | None
    reasoning_effort: ReasoningEffort | None
    llm_switch_reason: LlmSwitchReason | None
    llm_context_compacted: bool
    status: NodeLogStatus
    pending_question: str | None
    pending_decision_id: uuid.UUID | None = None
    pending_plan_text: str | None
    pending_options: list[dict[str, str]] | None
    started_at: datetime | None
    finished_at: datetime | None

    @model_validator(mode="after")
    def estimate_legacy_cost(self) -> NodeLogResponse:
        self.token_usage = with_text_cost(
            self.token_usage, self.rendered_prompt, self.llm_output_text, self.llm_model
        )
        return self


class DecisionRequest(BaseModel):
    """
    Раздел 9.6: ответ на `awaiting_input`/`plan_review`.

    ``decision_id`` — идентификатор текущего вопроса из `pending_decision_id`.
    Для записей без идентификатора поле можно опустить.
    ``option_id`` — выбор одной из `pending_options` (включая варианты
    решения по плану, раздел 9.3); ``feedback_text`` — необязательный
    свободный текст, для "Доработать план" — пожелания к плану.
    """

    node_log_id: uuid.UUID
    decision_id: uuid.UUID | None = None
    option_id: str
    feedback_text: str | None = None


class FreeformPromptRequest(BaseModel):
    raw_prompt_text: str


class LibraryPromptAddRequest(BaseModel):
    node_id: uuid.UUID


class TaskLibraryPromptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    node_id: uuid.UUID
    last_run_status: LibraryPromptRunStatus
    last_run_at: datetime | None


class TaskLibraryPromptListItem(TaskLibraryPromptResponse):
    """Строка таблицы «Системные промты задачи» (раздел 15.2): кнопка ■
    останавливает ``active_request_id`` — запрос в очереди или в работе."""

    name: str
    node_type: NodeType
    active_request_id: uuid.UUID | None


class ManualRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    command_name: str | None = None
    command_revision: int | None = None
    id: uuid.UUID
    request_type: ManualRequestType
    node_id: uuid.UUID | None
    raw_prompt_text: str | None
    status: ManualRequestStatus
    requested_at: datetime


class InjectionResultResponse(BaseModel):
    """
    Итог «Влить в текущий ход» / «Отменить» (раздел 7.3): ``ok`` — действие
    выполнено; иначе ``reason`` — почему нет (`no_turn`, `awaiting_decision`,
    `nothing_to_inject`, `nothing_to_cancel`, `too_late`, `failed`).
    """

    ok: bool
    request_id: uuid.UUID | None = None
    reason: str | None = None
    message: str | None = None


class TaskNodeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    node_id: uuid.UUID
    order_index: int
    is_enabled: bool
    pause_after: bool
    name: str
    node_type: NodeType
    editable: bool
    is_custom: bool
    prompt_template: str | None
    command_invocation: str | None
    reasoning_effort: ReasoningEffort | None


class TaskCustomNodeContent(BaseModel):
    """Раздел 13.1: свой промт задачи — промт или слэш-команда."""

    name: str
    node_type: NodeType
    prompt_template: str | None = None
    command_invocation: str | None = None
    # Раздел 3.1: уровень рассуждений своего промта; `None` — уровень аккаунта.
    reasoning_effort: ReasoningEffort | None = None


class TaskCustomNodeCreateRequest(TaskCustomNodeContent):
    """``after_task_node_id`` — нода, после которой вставить; `None` — в начало."""

    after_task_node_id: uuid.UUID | None = None
    pause_after: bool = False


class TaskNodeUpdateRequest(BaseModel):
    """
    Раздел 13.1, 13.2: включение ноды и текст своей ноды — по правилу
    редактируемости, отметка «пауза после» — в любом статусе.
    """

    is_enabled: bool | None = None
    pause_after: bool | None = None
    content: TaskCustomNodeContent | None = None

    @model_validator(mode="after")
    def _require_change(self) -> Self:
        if self.is_enabled is None and self.pause_after is None and self.content is None:
            raise ValueError("Нужно передать is_enabled, pause_after или content")
        return self


class ArtifactResponse(BaseModel):
    """
    Раздел 14.3, 15.2: файл артефактов задачи; `path` — относительно её каталога.
    """

    model_config = ConfigDict(from_attributes=True)

    path: str
    size: int
    modified_at: datetime


class ArchivedTaskResponse(BaseModel):
    """Раздел 15.1: строка раздела «Архив»."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    title: str
    archived_from_status: TaskStatus | None
    # Название категории подставляет выборка архива (JOIN), у задачи его нет.
    category_name: str | None = None
    finished_at: datetime | None
    archived_at: datetime | None
    repo_cleaned_at: datetime | None
    session_cleaned_at: datetime | None
    artifacts_cleaned_at: datetime | None
    created_by: uuid.UUID


class ArchivedTaskPageResponse(BaseModel):
    items: list[ArchivedTaskResponse]
    total: int
    page: int
    page_size: int
