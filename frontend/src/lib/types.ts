/**
 * Зеркало типов backend/db/models/enums.py и backend/api/schemas/.
 * Источник истины — сами эти файлы; при расхождении обновлять отсюда.
 */

export const UserRole = { ADMIN: "admin", USER: "user" } as const;
export type UserRole = (typeof UserRole)[keyof typeof UserRole];

export const TaskStatus = {
  NEW: "new",
  /** Раздел 14.4: до запуска — обсуждение с агентом в чате. */
  REFINING: "refining",
  DEFINED: "defined",
  /** Раздел 14.4: очередь дневного воркера. */
  READY: "ready",
  /** Раздел 14.4: очередь ночного воркера — только в ночном окне. */
  NIGHT_WORKER: "night_worker",
  QUEUED: "queued",
  IN_PROGRESS: "in_progress",
  PAUSED: "paused",
  PLAN_REVIEW: "plan_review",
  AWAITING_INPUT: "awaiting_input",
  REBASE_CONFLICT: "rebase_conflict",
  /** Раздел 19.7: все LLM-аккаунты на пороге — ждёт сброса лимита. */
  AWAITING_LIMIT: "awaiting_limit",
  FAILED: "failed",
  DONE: "done",
  /** Раздел 14.2: завершённая задача через N дней автора; на дашборде не видна. */
  ARCHIVED: "archived",
} as const;
export type TaskStatus = (typeof TaskStatus)[keyof typeof TaskStatus];

export const PermissionMode = {
  PLAN: "plan",
  DEFAULT: "default",
  ACCEPT_EDITS: "acceptEdits",
  BYPASS_PERMISSIONS: "bypassPermissions",
} as const;
export type PermissionMode = (typeof PermissionMode)[keyof typeof PermissionMode];

export const RemoteControlStatus = {
  CONNECTED: "connected",
  DISCONNECTED: "disconnected",
  RECONNECTING: "reconnecting",
  /** Раздел 6.3: мост через LLM-прокси невозможен. */
  UNAVAILABLE: "unavailable",
} as const;
export type RemoteControlStatus = (typeof RemoteControlStatus)[keyof typeof RemoteControlStatus];

export const RepositoryRole = { READ_ONLY: "read_only", READ_WRITE: "read_write" } as const;
export type RepositoryRole = (typeof RepositoryRole)[keyof typeof RepositoryRole];

export const MergeStatus = {
  NOT_PUSHED: "not_pushed",
  PUSHED: "pushed",
  MERGED: "merged",
  CONFLICT: "conflict",
} as const;
export type MergeStatus = (typeof MergeStatus)[keyof typeof MergeStatus];

export const NodeType = {
  PLAIN_PROMPT: "plain_prompt",
  SLASH_COMMAND: "slash_command",
  SCRIPT: "script",
  CLEAR_CONTEXT: "clear_context",
  PLAN_PROMPT: "plan_prompt",
} as const;
export type NodeType = (typeof NodeType)[keyof typeof NodeType];

export const ScriptLanguage = { PYTHON: "python", BASH: "bash" } as const;
export type ScriptLanguage = (typeof ScriptLanguage)[keyof typeof ScriptLanguage];

export const LibraryPromptRunStatus = {
  NEVER_RUN: "never_run",
  QUEUED: "queued",
  RUNNING: "running",
  SUCCESS: "success",
  FAILED: "failed",
  STOPPED: "stopped",
} as const;
export type LibraryPromptRunStatus =
  (typeof LibraryPromptRunStatus)[keyof typeof LibraryPromptRunStatus];

export const ManualRequestType = {
  LIBRARY_PROMPT: "library_prompt",
  FREEFORM_PROMPT: "freeform_prompt",
  PARENT_SUMMARY: "parent_summary",
} as const;
export type ManualRequestType = (typeof ManualRequestType)[keyof typeof ManualRequestType];

export const ManualRequestStatus = {
  QUEUED: "queued",
  PROCESSING: "processing",
  /** Влит в идущий ход и ещё не взят агентом (раздел 7.3). */
  INJECTED: "injected",
  DONE: "done",
  CANCELLED: "cancelled",
} as const;
export type ManualRequestStatus = (typeof ManualRequestStatus)[keyof typeof ManualRequestStatus];

export const NodeLogTriggerType = {
  PIPELINE: "pipeline",
  LIBRARY_MANUAL: "library_manual",
  FREEFORM_MANUAL: "freeform_manual",
  SUMMARY_FOR_CHILD: "summary_for_child",
  PARENT_SUMMARY: "parent_summary",
} as const;
export type NodeLogTriggerType = (typeof NodeLogTriggerType)[keyof typeof NodeLogTriggerType];

export const NodeLogStatus = {
  PENDING: "pending",
  RUNNING: "running",
  AWAITING_DECISION: "awaiting_decision",
  SUCCESS: "success",
  FAILED: "failed",
  STOPPED: "stopped",
} as const;
export type NodeLogStatus = (typeof NodeLogStatus)[keyof typeof NodeLogStatus];

export const AppLogLevel = {
  DEBUG: "debug",
  INFO: "info",
  WARNING: "warning",
  ERROR: "error",
  CRITICAL: "critical",
} as const;
export type AppLogLevel = (typeof AppLogLevel)[keyof typeof AppLogLevel];

export const LlmAccountStatus = {
  LOGIN_REQUIRED: "login_required",
  ACTIVE: "active",
  RATE_LIMITED: "rate_limited",
  DISABLED: "disabled",
} as const;
export type LlmAccountStatus = (typeof LlmAccountStatus)[keyof typeof LlmAccountStatus];

/** Раздел 19.7: общая шкала уровня рассуждений, от меньшего к большему. */
export const ReasoningEffort = {
  LOW: "low",
  MEDIUM: "medium",
  HIGH: "high",
  XHIGH: "xhigh",
  MAX: "max",
} as const;
export type ReasoningEffort = (typeof ReasoningEffort)[keyof typeof ReasoningEffort];

/** Раздел 19.7: почему обращение ушло не на аккаунт прежнего обращения. */
export const LlmSwitchReason = {
  START: "start",
  KEPT: "kept",
  /** Новое окно по плановому шагу и более срочное запущенное окно. */
  WINDOW_PLANNED: "window_planned",
  WINDOW_BALANCE: "window_balance",
  THRESHOLD_5H: "threshold_5h",
  /** Только в истории прежних версий: недельного порога больше нет. */
  THRESHOLD_WEEK: "threshold_week",
  WEEK_EXHAUSTED: "week_exhausted",
  RATE_LIMITED: "rate_limited",
  LOGIN_REQUIRED: "login_required",
  DISABLED: "disabled",
  UNSUITABLE: "unsuitable",
  ALL_ABOVE_THRESHOLD: "all_above_threshold",
} as const;
export type LlmSwitchReason = (typeof LlmSwitchReason)[keyof typeof LlmSwitchReason];

/** Раздел 15.2: событие сессии задачи в ленте чата. */
export const TaskSessionEventKind = {
  /** Нода `clear_context` или ручная очистка в `failed`. */
  CONTEXT_CLEARED: "context_cleared",
  /** Агент работает в новой сессии, а не продолжает прежнюю. */
  SESSION_STARTED: "session_started",
} as const;
export type TaskSessionEventKind = (typeof TaskSessionEventKind)[keyof typeof TaskSessionEventKind];

export interface TaskSessionEvent {
  id: string;
  kind: TaskSessionEventKind;
  created_at: string;
}

/** Раздел 19.7: состояние лимита аккаунта для бейджа в списке аккаунтов. */
export const LlmLimitState = {
  EXCLUDED: "excluded",
  EXHAUSTED: "exhausted",
  AT_THRESHOLD: "at_threshold",
  RUNNING: "running",
  FREE: "free",
} as const;
export type LlmLimitState = (typeof LlmLimitState)[keyof typeof LlmLimitState];

/** Раздел 19.7: состояние входа OAuth через прокси. */
export const LlmLoginState = { WAIT: "wait", OK: "ok", ERROR: "error" } as const;
export type LlmLoginState = (typeof LlmLoginState)[keyof typeof LlmLoginState];

export const EnvVariableScope = { GLOBAL: "global", REPOSITORY: "repository" } as const;
export type EnvVariableScope = (typeof EnvVariableScope)[keyof typeof EnvVariableScope];

export const McpAuthType = {
  NONE: "none",
  API_KEY: "api_key",
  BEARER_TOKEN: "bearer_token",
} as const;
export type McpAuthType = (typeof McpAuthType)[keyof typeof McpAuthType];

export const McpIsolationMode = {
  NONE: "none",
  ISOLATED_FLAG: "isolated_flag",
  PER_TASK_DATA_DIR: "per_task_data_dir",
} as const;
export type McpIsolationMode = (typeof McpIsolationMode)[keyof typeof McpIsolationMode];

export const PeriodicScheduleType = { INTERVAL: "interval", CRONTAB: "crontab" } as const;
export type PeriodicScheduleType = (typeof PeriodicScheduleType)[keyof typeof PeriodicScheduleType];

export const PeriodicRunStatus = {
  SUCCESS: "success",
  FAILED: "failed",
  RUNNING: "running",
} as const;
export type PeriodicRunStatus = (typeof PeriodicRunStatus)[keyof typeof PeriodicRunStatus];

// --- Пользователь / auth --------------------------------------------------

export interface CurrentUser {
  id: string;
  email: string;
  role: UserRole;
}

export interface LoginResponse {
  user: CurrentUser;
}

export interface User {
  id: string;
  email: string;
  git_user_name: string | null;
  git_user_email: string | null;
  os_username: string | null;
  role: UserRole;
  is_active: boolean;
  created_at: string;
  /** Раздел 15.1: публичный ключ входа в SFTP-шлюз — действует сразу. */
  ssh_public_key: string | null;
  ssh_key_fingerprint: string | null;
  /** Раздел 16.2: последний вход в SFTP-шлюз по этому ключу. */
  ssh_key_last_used_at: string | null;
  /** Раздел 15.6: личный доступ к Jira; токен не возвращается — только признак. */
  jira_email: string | null;
  jira_token_set: boolean;
  /** Раздел 19.7: порог 5-часового окна лимита, в процентах; не переступается. */
  llm_switch_threshold_5h_pct: number;
  /** Раздел 19.7: `/compact` при смене LLM-аккаунта на границе хода. */
  ci_agent_provider: string;
  ci_agent_effort: ReasoningEffort;
  ci_agent_model: string;
  chat_auto_hide_days: number;
  chat_start_llm_account_id: string | null;
  llm_compact_on_switch: boolean;
  /** Раздел 14.4: лимит параллельных задач, задаёт администратор (1–50). */
  max_parallel_tasks: number;
  /** Раздел 14.2: через сколько дней после завершения задача уходит в архив; 0 — никогда. */
  archive_after_days: number;
  /** Раздел 14.2: через сколько дней после завершения очищаются репозитории; 0 — никогда. */
  cleanup_repos_after_days: number;
  /** Раздел 14.3: через сколько дней после завершения удаляются артефакты архивной задачи; 0 — никогда. */
  artifacts_retention_days: number;
}

/** Разделы 14.2, 14.3, 17.2: срок хранения выключен — данные хранятся бессрочно. */
/** Границы порога расхода LLM-аккаунта, % — как `MIN/MAX_LLM_SWITCH_THRESHOLD_PCT` backend. */
export const MIN_LLM_THRESHOLD_PCT = 1;
export const MAX_LLM_THRESHOLD_PCT = 100;
/** Верхняя граница минимума контекста для сжатия — как `MAX_LLM_COMPACT_MIN_CONTEXT_CHARS` backend. */
export const MAX_LLM_COMPACT_MIN_CONTEXT_CHARS = 10_000_000;
export const RETENTION_FOREVER = 0;
/** Верхняя граница сроков хранения — как `MAX_RETENTION_DAYS` backend. */
export const MAX_RETENTION_DAYS = 3650;

export interface LlmThresholdsUpdate {
  five_hour_pct: number;
}

export interface LlmCompactUpdate {
  enabled: boolean;
}

/** Раздел 15.2: ближайший сброс, которого ждут задачи пользователя; null — ожидания нет. */
export interface LlmLimit {
  wait_until: string | null;
}

/** `jira_token`: `null` — оставить сохранённый, пустая строка — удалить. */
export interface JiraConnectionUpdate {
  jira_email: string | null;
  jira_token: string | null;
}

/** Раздел 15.6: адрес Jira задаёт администратор; `null` — импорт недоступен. */
export interface JiraServer {
  jira_url: string | null;
}

/** Раздел 15.6: вложения Jira ещё копируются в артефакты задачи. */
export interface JiraAttachmentCopy {
  pending: boolean;
}

/** Раздел 15.6: поля формы новой задачи из задачи Jira. */
export interface JiraIssueDraft {
  code: string;
  title: string;
  description: string;
  issue_url: string;
  attachments: Array<{ filename: string; size: number }>;
}

/** Раздел 15.1: данные для подключения к SFTP-шлюзу. */
export interface SftpConnection {
  host: string;
  port: number;
  username: string | null;
  /** `null` — шлюз ещё ни разу не запускался. */
  host_key_fingerprint: string | null;
}

export interface SshKeyUpdateRequest {
  public_key: string;
}

export interface UserUpdateRequest {
  role?: UserRole | null;
  is_active?: boolean | null;
  os_username?: string | null;
  max_parallel_tasks?: number | null;
  /** 0 — срок выключен; поле не передано — не меняется. */
  archive_after_days?: number;
  cleanup_repos_after_days?: number;
  artifacts_retention_days?: number;
}

export interface AllowedEmail {
  id: string;
  email: string;
  added_by: string | null;
  created_at: string;
}

// --- Задачи ----------------------------------------------------------------

export interface Task {
  manual_requests_closed?: boolean;
  id: string;
  code: string;
  title: string;
  description: string;
  /** Раздел 15.6: описание, отрисованное Jira в HTML, — только для показа; `null` без импорта и после правки описания. */
  description_html?: string | null;
  guide_url: string | null;
  /** Раздел 15.6: задача Jira, из которой задача импортирована. */
  jira_issue_url: string | null;
  status: TaskStatus;
  pipeline_id: string | null;
  /** Стартовый аккаунт; дальше аккаунт переключается автоматически (раздел 19.7). */
  llm_account_id: string | null;
  /** Аккаунт, на котором сейчас работает сессия; null — сессия ещё не обращалась к модели. */
  current_llm_account_id: string | null;
  parent_task_id: string | null;
  use_parent_summary: boolean;
  session_id: string | null;
  current_permission_mode: PermissionMode | null;
  auto_accept_plan: boolean;
  remote_control_status: RemoteControlStatus;
  scheduled_start_at: string | null;
  auto_start_enabled: boolean;
  last_failed_order_index: number | null;
  repo_cleaned_at: string | null;
  /** Раздел 14.2: переход в `done`/`failed`; от него считаются сроки архива и очистки. */
  finished_at?: string | null;
  archived_at?: string | null;
  /** Итоговый статус задачи в архиве — `done` или `failed`. */
  archived_from_status?: TaskStatus | null;
  /** Раздел 6.4, 14.3: история сессии и артефакты архивной задачи удалены по сроку хранения. */
  session_cleaned_at?: string | null;
  artifacts_cleaned_at?: string | null;
  /** Раздел 14.4: больше — раньше в очереди автора. */
  queue_priority: number;
  /** Когда задача встала в `ready`/`night_worker`. */
  ready_at: string | null;
  /** «Занимать слот параллельного запуска задач» — для ручного запуска и чата. */
  occupies_slot: boolean;
  launched_manually: boolean;
  /** Воркер ведёт чат в `refining`: ввод и смена статуса ждут конца ответа. */
  chat_active: boolean;
  /** Место (с 1) в очереди автора у задачи в `ready`/`night_worker`. */
  queue_position: number | null;
  /** Раздел 19.7: статус до `awaiting_limit` — в него задача вернётся после сброса. */
  limit_wait_from_status?: TaskStatus | null;
  /** Ближайший сброс лимита, которого ждёт задача. */
  limit_wait_until?: string | null;
  /** Раздел 15.7: категория автора; null — без категории. */
  category_id?: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

/** Раздел 15.7: категория задачи — личная, её настройки копируются в новую задачу. */
export interface TaskCategory {
  id: string;
  name: string;
  pipeline_id: string | null;
  auto_accept_plan: boolean;
  library_prompt_ids: string[];
  queue_priority: number;
  occupies_slot: boolean;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export type TaskCategoryRequest = Pick<
  TaskCategory,
  "name" | "pipeline_id" | "auto_accept_plan" | "library_prompt_ids" | "queue_priority" | "occupies_slot"
>;

/** Раздел 15.1: слоты пользователя над списком задач дашборда. */
export interface QueueSummary {
  max_parallel_tasks: number;
  occupied: number;
  ready: number;
  night_worker: number;
}

export interface TaskRepositoryAttach {
  repository_id: string;
  role: RepositoryRole;
  base_branch: string;
}

/** Раздел 14.2 «Дублировать задачу»: те же поля формы, без родителя. */
export interface TaskDuplicateRequest {
  code: string;
  title: string;
  description: string;
  guide_url?: string | null;
  llm_account_id?: string | null;
  repositories?: TaskRepositoryAttach[];
}

export interface TaskCreateRequest extends TaskDuplicateRequest {
  parent_task_id?: string | null;
  use_parent_summary?: boolean;
  /** Раздел 15.6: ссылка и вложения задачи Jira берутся по ключу. */
  jira_issue_key?: string | null;
  /** Раздел 15.7: настройки категории копируются в новую задачу. */
  category_id?: string | null;
}

/**
 * PATCH /tasks/{id}: auto_accept_plan — до `done`, приоритет, слот и
 * категория — всегда, остальное — только в статусах до запуска.
 */
export interface TaskUpdateRequest {
  title?: string;
  description?: string;
  guide_url?: string | null;
  llm_account_id?: string | null;
  auto_start_enabled?: boolean;
  scheduled_start_at?: string | null;
  auto_accept_plan?: boolean;
  /** Раздел 14.4: приоритет и галочка слота меняются в любом статусе. */
  queue_priority?: number;
  occupies_slot?: boolean;
  /** Раздел 15.7: задаче до запуска без пайплайна достаётся пайплайн категории. */
  category_id?: string | null;
}

export interface TaskRepository {
  id: string;
  repository_id: string;
  role: RepositoryRole;
  branch_name: string;
  base_branch: string;
  pushed_at: string | null;
  merge_status: MergeStatus;
  rebase_requested_at: string | null;
  /** Раздел 3.2: `null` — привязку добавили, клона ещё нет. */
  cloned_at: string | null;
}

/** Раздел 3.2: репозитории, добавляемые к уже созданной задаче. */
export interface TaskRepositoriesAddRequest {
  repositories: TaskRepositoryAttach[];
}

export interface PendingOption {
  id: string;
  label: string;
}

export interface NodeLog {
  token_usage?: import("./tokenUsage").TokenUsageSummary | null;
  activity_expected_events: number | null;
  command_name?: string | null;
  command_revision?: number | null;
  id: string;
  node_id: string | null;
  trigger_type: NodeLogTriggerType;
  attempt_number: number;
  rendered_prompt: string | null;
  llm_output_text: string | null;
  user_input_text: string | null;
  /** Длина ответа в момент запроса решения (раздел 15.2); null — решения не было. */
  decision_output_offset: number | null;
  script_stdout: string | null;
  script_exit_code: number | null;
  /** Почему выполнение не удалось (раздел 15.2): таймаут, сбой сессии. */
  error_message: string | null;
  /** Раздел 19.7: аккаунт, модель и уровень (на шкале провайдера) обращения к модели. */
  llm_account_id: string | null;
  llm_model: string | null;
  reasoning_effort: ReasoningEffort | null;
  /** null — аккаунт не сменился по сравнению с прежним обращением. */
  llm_switch_reason: LlmSwitchReason | null;
  /** Раздел 19.7: перед обращением контекст сессии сжат `/compact`. */
  llm_context_compacted: boolean;
  status: NodeLogStatus;
  pending_question: string | null;
  pending_decision_id?: string | null;
  pending_plan_text: string | null;
  pending_options: PendingOption[] | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface DecisionRequest {
  node_log_id: string;
  decision_id?: string;
  option_id: string;
  feedback_text?: string | null;
}

export interface ManualRequest {
  command_name?: string | null;
  command_revision?: number | null;
  id: string;
  request_type: ManualRequestType;
  node_id: string | null;
  raw_prompt_text: string | null;
  status: ManualRequestStatus;
  requested_at: string;
}

/** Ответ на «Влить в текущий ход» / «Отменить»: `reason` — причина отказа (раздел 7.3). */
export interface InjectionResult {
  ok: boolean;
  request_id: string | null;
  reason: string | null;
  message: string | null;
}

export interface TaskLibraryPrompt {
  id: string;
  node_id: string;
  last_run_status: LibraryPromptRunStatus;
  last_run_at: string | null;
}

/** Строка таблицы «Системные промты задачи»: ■ останавливает `active_request_id`. */
export interface TaskLibraryPromptItem extends TaskLibraryPrompt {
  name: string;
  node_type: NodeType;
  active_request_id: string | null;
}

/** Снимок ноды пайплайна в задаче (`task_nodes`, раздел 13.1). */
export interface TaskNodeItem {
  id: string;
  node_id: string;
  order_index: number;
  is_enabled: boolean;
  /** Раздел 13.1: после успеха ноды задача встаёт на паузу. */
  pause_after: boolean;
  name: string;
  node_type: NodeType;
  editable: boolean;
  /** Раздел 13.1: свой промт задачи; текст приходит только у него. */
  is_custom: boolean;
  prompt_template: string | null;
  command_invocation: string | null;
  reasoning_effort: ReasoningEffort | null;
}

/** Раздел 13.1: свой промт задачи — промт или слэш-команда. */
export interface TaskCustomNodeContent {
  name: string;
  node_type: NodeType;
  prompt_template: string | null;
  command_invocation: string | null;
  /** Раздел 3.1: `null` — уровень аккаунта по умолчанию. */
  reasoning_effort: ReasoningEffort | null;
}

/** `after_task_node_id` — нода, после которой вставить; `null` — в начало. */
export interface TaskCustomNodeCreateRequest extends TaskCustomNodeContent {
  after_task_node_id: string | null;
}

/** Раздел 13.1, 13.2: `is_enabled` и `content` — по правилу редактируемости, `pause_after` — в любом статусе. */
export interface TaskNodeUpdateRequest {
  is_enabled?: boolean;
  pause_after?: boolean;
  content?: TaskCustomNodeContent;
}

/** Раздел 3.1, 15.2: переменная уровня задачи; значение — только через reveal. */
export interface TaskEnvVariable {
  id: string;
  key: string;
}

/** Раздел 14.3: файл артефактов задачи; `path` — относительно её каталога. */
export interface TaskArtifact {
  path: string;
  size: number;
  modified_at: string;
}

/** Раздел 13.3, 15.2: нода, которая берёт вывод у отключаемой. */
export interface NodeDependent {
  node_id: string;
  name: string;
}

export interface PipelineDependentsRequest {
  node_id: string;
  enabled_node_ids: string[];
}

export interface BindPipelineRequest {
  pipeline_id: string;
  disabled_node_ids: string[];
}

/** События `/ws/tasks/{id}/status` (раздел 15.2, 18.1). */
export interface TaskStatusEvent {
  type: "status";
  task_id: string;
  status: TaskStatus;
}

export interface TaskOutputDeltaEvent {
  type: "output_delta";
  node_log_id: string;
  text: string;
}

/** Раздел 19.7: воркер переключил сессию на другой аккаунт. */
export interface TaskLlmAccountEvent {
  type: "llm_account";
  task_id: string;
  current_llm_account_id: string | null;
}

/** Раздел 14.4: воркер начал или закончил чат в «Уточняется» — статус не меняется. */
export interface TaskChatEvent {
  type: "chat";
  task_id: string;
  chat_active: boolean;
}

export type TaskSocketEvent =
  | { type: "activity_changed"; node_log_id: string; sequence: number }
  | TaskStatusEvent
  | TaskOutputDeltaEvent
  | TaskLlmAccountEvent
  | TaskChatEvent;

/** Накопленный потоковый текст по `node_logs.id`. */
export type TaskOutputStream = Record<string, string>;

// --- Пайплайны и ноды --------------------------------------------------

export interface Pipeline {
  id: string;
  name: string;
  is_archived: boolean;
  created_by: string;
}

export interface NodeItem {
  test_repository_id?: string | null;
  test_check?: string | null;
  slash_name?: string | null;
  argument_hint?: string | null;
  revision?: number;
  id: string;
  pipeline_id: string | null;
  order_index: number | null;
  name: string;
  description: string | null;
  node_type: NodeType;
  prompt_template: string | null;
  command_invocation: string | null;
  script_language: ScriptLanguage | null;
  script_content: string | null;
  docker_image: string | null;
  guide_url: string | null;
  is_skipped: boolean;
  pause_after: boolean;
  is_library_item: boolean;
  llm_output_last_n: number | null;
  /** Раздел 11.1: null — уровень по умолчанию аккаунта задачи. */
  reasoning_effort: ReasoningEffort | null;
  is_archived: boolean;
  created_by: string;
  /** Раздел 7.6: нода пайплайна выполняет этот промт библиотеки (текст, скрипт и гайд — его). */
  library_node_id?: string | null;
  /** Аргументы промта библиотеки — как после `/имя` в чате. */
  library_arguments?: string | null;
  library_plan_mode?: boolean;
}

export interface NodeCreateRequest {
  test_repository_id?: string | null;
  test_check?: string | null;
  slash_name?: string | null;
  argument_hint?: string | null;
  pipeline_id?: string | null;
  order_index?: number | null;
  name: string;
  description?: string | null;
  node_type: NodeType;
  prompt_template?: string | null;
  command_invocation?: string | null;
  script_language?: ScriptLanguage | null;
  script_content?: string | null;
  docker_image?: string | null;
  /** `null` — значение из «Системных настроек» (раздел 15.5). */
  guide_url?: string | null;
  is_skipped?: boolean;
  pause_after?: boolean;
  llm_output_last_n?: number | null;
  reasoning_effort?: ReasoningEffort | null;
  /** `null` — свой текст ноды, без ссылки на библиотеку. */
  library_node_id?: string | null;
  library_arguments?: string | null;
  library_plan_mode?: boolean;
}

export type NodeUpdateRequest = Partial<NodeCreateRequest> & { is_archived?: boolean };

// --- Репозитории / шаблоны -----------------------------------------------

export interface Repository {
  available_for_chats?: boolean;
  test_profile?: TestProfile | null;
  git_credential_id?: string | null;
  id: string;
  name: string;
  git_url: string;
  /** Базовая ветка, которую форма задачи подставляет при выборе репозитория. */
  default_branch: string;
  default_template_id: string | null;
}

export interface RepositoryCreateRequest {
  available_for_chats?: boolean;
  test_profile?: TestProfile | null;
  name: string;
  git_url: string;
  default_branch?: string;
  default_template_id?: string | null;
  git_credential_id?: string | null;
}

/** Раздел 3.1: адрес и доступ из формы репозитория — её можно ещё не сохранять. */
export interface RepositoryDefaultBranchRequest {
  git_url: string;
  git_credential_id: string | null;
}

export interface RepositoryDefaultBranchResponse {
  default_branch: string;
}

export type RepositoryUpdateRequest = Partial<RepositoryCreateRequest>;

export interface TemplateFileTree {
  [path: string]: string;
}

export interface Template {
  id: string;
  name: string;
  files: TemplateFileTree;
  /** Пути из `files`, загруженные с диска: форма открывает их в режиме «Из файла». */
  uploaded_file_paths: string[];
  mcp_server_ids: string[];
  created_by: string;
}

export interface TemplateCreateRequest {
  name: string;
  files: TemplateFileTree;
  uploaded_file_paths?: string[];
  mcp_server_ids?: string[];
}

export type TemplateUpdateRequest = Partial<TemplateCreateRequest>;

export interface TemplatePreviewRequest {
  text: string;
  scope: "pipeline" | "library" | "freeform";
  task_id?: string | null;
  /** Только для scope = "pipeline": позиция ноды задаёт доступные {{node.*}}. */
  node_id?: string | null;
  pipeline_id?: string | null;
  order_index?: number | null;
  /** Только для scope = "library": аргументы команды, как после /имя; $1 — первый. */
  arguments?: string | null;
  /** Гайд ноды для {{node.guide_url}} (раздел 5). */
  guide_url?: string | null;
}

export interface TemplatePreviewResponse {
  rendered_text: string;
}

// --- LLM-аккаунты ----------------------------------------------------------

/** Провайдер из реестра трекера (раздел 19.7). */
export interface LlmProvider {
  id: string;
  label: string;
  /** Опрашивается ли расход окон: без него аккаунт переключается только по лимиту. */
  reports_usage: boolean;
  plan_prompt_allowed: boolean;
}

export interface LlmAccount {
  id: string;
  label: string;
  provider: string;
  /** Есть ли у аккаунта учётка в прокси (вход выполнялся). */
  signed_in: boolean;
  default_model: string | null;
  default_effort: ReasoningEffort;
  /** Место в порядке переключения (раздел 19.7). */
  switch_order: number;
  status: LlmAccountStatus;
  disabled_reason?: string | null;
  rate_limit_resets_at: string | null;
  /** Расход окон лимита в процентах — строки Decimal; null — неизвестен. */
  usage_5h_pct: string | null;
  usage_week_pct: string | null;
  usage_5h_resets_at: string | null;
  usage_week_resets_at: string | null;
  usage_checked_at: string | null;
  reports_usage?: boolean | null;
  usage_5h_supported?: boolean | null;
  usage_week_supported?: boolean | null;
  usage_plan?: string | null;
  usage_attempted_at?: string | null;
  usage_error?: string | null;
  /** Раздел 19.2: владелец аккаунта — тот, кто его завёл. */
  created_by: string;
  /** Раздел 15.1: состояние лимита, его конец (сброс окна или недели) и задачи на аккаунте. */
  limit_state: LlmLimitState;
  limit_state_until: string | null;
  active_tasks: number;
}

export interface LlmAccountCreateRequest {
  label: string;
  provider: string;
}

export interface LlmAccountUpdateRequest {
  label?: string;
  default_model?: string;
  default_effort?: ReasoningEffort;
  enabled?: boolean;
}

export interface LlmLoginStart {
  url: string;
  state: string;
  /** Раздел 19.5: после этого времени прокси не примет адрес после входа. */
  expires_at: string;
}

export interface LlmLoginStatus {
  state: LlmLoginState;
  error: string | null;
}

// --- LLM-прокси (администрирование, раздел 15.5) ---------------------------

export interface ProxyCredential {
  name: string;
  provider: string;
  disabled: boolean;
  requires_sign_in: boolean;
  quota_blocked: boolean;
  status: string | null;
  /** null — учётка прокси без аккаунта трекера («без владельца»). */
  account_id: string | null;
  account_label: string | null;
  account_status: LlmAccountStatus | null;
  owner_email: string | null;
  usage_5h_pct: string | null;
  usage_week_pct: string | null;
  reports_usage?: boolean | null;
  usage_5h_supported?: boolean | null;
  usage_week_supported?: boolean | null;
  usage_plan?: string | null;
  usage_checked_at?: string | null;
  usage_attempted_at?: string | null;
  usage_error?: string | null;
}

export interface ProxyState {
  available: boolean;
  error: string | null;
  version: string;
  latest_version: string | null;
  credentials: ProxyCredential[];
}

// --- Переменные окружения --------------------------------------------------

export interface EnvVariable {
  id: string;
  key: string;
  is_secret: boolean;
  scope: EnvVariableScope;
  repository_id: string | null;
}

export interface EnvVariableCreateRequest {
  key: string;
  value: string;
  is_secret?: boolean;
  scope: EnvVariableScope;
  repository_id?: string | null;
}

export interface EnvVariableUpdateRequest {
  value?: string;
  is_secret?: boolean;
}

// --- MCP-серверы -------------------------------------------------------

export interface McpServer {
  id: string;
  name: string;
  url: string;
  auth_type: McpAuthType;
  is_healthy: boolean;
  has_stateful_resource: boolean;
  isolation_mode: McpIsolationMode | null;
  isolation_path_template: string | null;
}

export interface McpServerCreateRequest {
  name: string;
  url: string;
  auth_type: McpAuthType;
  auth_config: string;
  has_stateful_resource?: boolean;
  isolation_mode?: McpIsolationMode | null;
  isolation_path_template?: string | null;
}

export type McpServerUpdateRequest = Partial<McpServerCreateRequest>;

// --- Административная часть -------------------------------------------

export interface PeriodicTask {
  id: string;
  name: string;
  display_name: string;
  description: string;
  task_path: string;
  schedule_type: PeriodicScheduleType;
  interval_seconds: number | null;
  crontab_expression: string | null;
  is_enabled: boolean;
  last_run_at: string | null;
  last_run_status: PeriodicRunStatus | null;
  next_run_at: string | null;
  image_retention_days?: number;
  last_result?: string | null;
}

export interface PeriodicTaskUpdateRequest {
  interval_seconds?: number;
  crontab_expression?: string;
  is_enabled?: boolean;
  image_retention_days?: number;
}

export interface AppLog {
  id: string;
  level: AppLogLevel;
  source: string;
  message: string;
  context: Record<string, unknown>;
  task_id: string | null;
  created_at: string;
}

/** Раздел 13.4: строка сводки выполнения нод по всем задачам. */
export interface NodeRun {
  node_log_id: string;
  task_id: string;
  task_code: string;
  node_id: string | null;
  node_name: string | null;
  trigger_type: NodeLogTriggerType;
  attempt_number: number;
  status: NodeLogStatus;
  started_at: string | null;
  finished_at: string | null;
}

/** Раздел 15.5: активная Celery-задача на одном из воркеров. */
export interface ActiveCeleryTask {
  worker: string;
  celery_task_id: string;
  name: string;
  started_at: string | null;
  task_id: string | null;
  task_code: string | null;
}

/** Раздел 15.5: значения по умолчанию для новых нод. */
export interface SystemSettings {
  test_memory_budget_mb: number;
  test_max_parallel_runs: number;
  test_build_cache_ttl_hours: number;
  disk_build_reserve_gib?: number;
  disk_warning_gib?: number;
  disk_critical_gib?: number;
  disk_emergency_gib?: number;
  disk_recovery_gib?: number;
  disk_cleanup_interval_hours?: number;
  disk_build_cache_max_gib?: number;
  disk_stopped_container_hours?: number;
  task_session_retention_days?: number;
  chat_session_retention_days?: number;
  chat_history_retention_days?: number;
  session_temp_retention_hours?: number;

  agent_activity_limit_mb: number;
  chat_direct_history_days: number;
  chat_hidden_direct_retention_days: number;
  chat_hidden_thread_retention_days: number;
  default_timeout_seconds: number;
  default_max_retries: number;
  default_retry_base_delay_seconds: number;
  /** Раздел 14.4: ночное окно по МСК, «ЧЧ:ММ:СС». */
  night_window_start: string;
  night_window_end: string;
  /** Раздел 17.2: сколько дней хранится журнал приложения; 0 — бессрочно. */
  app_logs_retention_days: number;
  test_logs_retention_hours: number;
  /** Раздел 15.8: начало дня «Дейли» по МСК, «ЧЧ:ММ:СС». */
  day_start_time: string;
  /** Раздел 19.7: недельный расход, с которого задача уходит на другой аккаунт, %. */
  llm_switch_threshold_week_pct: number;
  /** Раздел 19.7: короче этого контекст при смене аккаунта не сжимается, символов; 0 — всегда. */
  llm_compact_min_context_chars: number;
}

/**
 * Раздел 15.5, 15.6: адрес Jira для импорта задач. Доступ к GitLab API —
 * в учётных данных Git.
 */
export interface Integrations {
  jira_url: string | null;
}

export type IntegrationsUpdate = Integrations;

/** Раздел 20.4: итог бэкапа в S3 или проверки восстановления. */
export const BackupRunStatus = {
  RUNNING: "running",
  SUCCESS: "success",
  WARNING: "warning",
  FAILED: "failed",
} as const;
export type BackupRunStatus = (typeof BackupRunStatus)[keyof typeof BackupRunStatus];

/** Файл, который бэкап пропустил: занят или менялся всё время чтения. */
export interface BackupSkippedFile {
  component: string;
  path: string;
  reason: string;
}

export interface BackupRun {
  status: BackupRunStatus;
  started_at: string;
  finished_at: string | null;
  object_key: string | null;
  size_bytes: number | null;
  skipped_files: BackupSkippedFile[];
  error_message: string | null;
}

/** Раздел 15.5: настройки бэкапа в S3; секреты не возвращаются — только признак «задан». */
export interface BackupSettings {
  enabled: boolean;
  endpoint: string | null;
  region: string | null;
  bucket: string | null;
  access_key: string | null;
  secret_key_set: boolean;
  folder: string;
  retention_count: number;
  passphrase_set: boolean;
  last_backup: BackupRun | null;
  last_verify: BackupRun | null;
}

/** `secret_key` и `passphrase`: `null` — оставить сохранённые. */
export interface BackupSettingsUpdate {
  enabled: boolean;
  endpoint: string | null;
  region: string | null;
  bucket: string | null;
  access_key: string | null;
  secret_key: string | null;
  folder: string;
  retention_count: number;
  passphrase: string | null;
}

/** «Проверить подключение»: запись, чтение и папка в S3 по сохранённым настройкам. */
export interface BackupConnectionCheck {
  ok: boolean;
  message: string;
}

/** Раздел 15.5: в скольких задачах используется промт библиотеки. */
export interface LibraryUsage {
  node_id: string;
  task_count: number;
}

export interface ApiErrorBody {
  error: {
    code: string;
    message: string;
    request_id: string;
  };
}


export interface GitlabTestConfig {
  project_id: number;
  configuration_version: string;
  jobs: { preparation?: string[]; unit: string[]; lint: string[]; integration: string[] };
  test_only_jobs?: GitlabTestConfig["jobs"];
  timeout_seconds?: number;
}

export interface GitlabRemoteCheck {
  fallback_pending?: boolean;
  fallback_reason?: string | null;
  fallback_warning?: string;
  executor_switches?: number;
  original_check?: string | null;
  ref: string; sha: string; pipeline_id: number | null; web_url: string;
  warning: string | null; poll_errors: number;
  api_errors?: number; poll_count?: number; last_poll_duration_seconds?: number; last_success_at?: string;
  jobs: { coverage_failed?: boolean; id: number; name: string; status: string; web_url: string; failure_reason: string | null; duration: number | null; queued_duration: number | null }[];
  preparation_jobs?: GitlabRemoteCheck["jobs"];
  report: { total_count: number; success_count: number; failed_count: number; error_count: number; failures?: { name: string; system_output: string }[] } | null;
}

export interface TestProfile {
  full_runner?: "auto" | "gitlab" | "local";
  local_runner?: "compose" | "session";
  services?: ("mysql" | "postgres" | "redis")[];
  shared_services?: boolean;
  gitlab?: GitlabTestConfig | null;
  memory_reservation_mb?: number;
  start_dependencies?: Record<string, boolean>;
  failure_exit_codes?: Record<string, number[]>;
  working_directory?: string | null;
  compose_files: string[];
  service: string;
  commands: Record<string, string>;
  environment: Record<string, string>;
  timeout_seconds: number;
  finalization_timeout_seconds?: number;
  required_environment?: string[];
  min_free_disk_mb?: number;
  min_free_inodes?: number;
  preparation_timeout_seconds?: number | null;
  report_paths: string[];
}

export interface ContainerResources {
  id: string;
  name: string;
  service: string;
  measured_at: string;
  status: string;
  memory_bytes: number | null;
  memory_peak_bytes: number | null;
  memory_limit_bytes: number | null;
  swap_bytes?: number | null;
  swap_peak_bytes?: number | null;
  combined_bytes?: number | null;
  combined_peak_bytes?: number | null;
  cpu_percent: number | null;
  cpu_peak_percent: number | null;
  cpu_periods?: number | null;
  cpu_throttled_periods?: number | null;
  cpu_throttled_usec?: number | null;
  cpu_limit: number | null;
  pids: number | null;
  pids_limit: number | null;
  exit_code: number | null;
  oom_killed: boolean;
  health: string | null;
  error: string | null;
  logs: string | null;
}

export interface MemoryTotals {
  ram_bytes: number;
  swap_bytes: number;
  combined_bytes: number;
  ram_peak_bytes: number;
  swap_peak_bytes: number;
  combined_peak_bytes: number;
}

export interface SystemMemoryResources extends MemoryTotals {
  measured_at: string;
  budget_bytes: number | null;
  budget_exceeded: boolean;
  active_runs: number;
  parallel_limit: number;
  estimated_runs_bytes: number;
  host_available_ram_bytes: number | null;
  host_free_swap_bytes: number | null;
  components: Record<string, MemoryTotals>;
}

export interface TestRunDiagnosis {
  category: string;
  phase: string;
  reason: string;
  exit_code: number | null;
}

export interface RunResources {
  executor?: { container_id: string; oom_kills_start: number | null; oom_kills: number | null; oom_during_attempt: boolean | null } | null;
  pytest_failures?: { nodeid: string; when: string; traceback: string }[];
  pytest_failure_count?: number;
  report_diagnostics?: string[];
  system_memory?: SystemMemoryResources | null;
  phase?: string | null;
  phases?: { phase: string; started_at: string; finished_at: string | null; duration_seconds: number }[];
  diagnosis?: TestRunDiagnosis | null;
  wait_reason?: string | null;
  measured_at: string | null;
  containers: ContainerResources[];
  collection_error: string | null;
  finalized: boolean;
}

export interface TestExecutionResult {
  pytest_summary?: { passed: number; failed: number; errors: number; coverage_failed: boolean } | null;
  attempt_started_at: string;
  completed_at: string;
  status: string;
  exit_code: number | null;
  command_started: boolean;
  phase: "diagnostics" | "reports" | "cleanup" | "done";
  deadline_at?: string | null;
  finalization_error?: string | null;
}

export interface TestRun {
  provider?: "tracker" | "gitlab";
  revision?: string | null;
  remote?: GitlabRemoteCheck | null;
  attempts?: { status: string; remote?: { web_url?: string | null }; log_artifact?: string | null; report_files?: string[] }[];
  execution_result?: TestExecutionResult | null;
  resource_usage?: RunResources | null;
  id: string;
  task_id: string;
  repository_id: string;
  check: string;
  command?: string;
  infrastructure_attempts?: { attempt: number; error: string | null; exit_code: number | null; reason: string; started_at: string | null; finished_at: string | null }[];
  source: string;
  status: string;
  cancel_requested?: boolean;
  cleanup_status: string;
  cleanup_error: string | null;
  exit_code: number | null;
  logs: string;
  error: string | null;
  log_artifact?: string | null;
  logs_cleaned_at?: string | null;
  summary?: string | null;
  summary_error?: string | null;
  termination_reason?: string | null;
  report_files: string[];
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface CiAgentSettings {
  provider: string;
  model: string;
  effort: ReasoningEffort;
}

export interface CiAgentProviderOption {
  id: string;
  label: string;
  models: string[];
  efforts: ReasoningEffort[];
}
