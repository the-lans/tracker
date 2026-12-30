import type {
  DailyCalendar,
  DailyEvent,
  DailyMarkedTask,
  DailyPlan,
  DailyTemplate,
  GoogleCalendarConnection,
} from "@/lib/daily.types";
import {
  BackupRunStatus,
  LibraryPromptRunStatus,
  LlmAccountStatus,
  LlmLimitState,
  MergeStatus,
  ManualRequestStatus,
  ManualRequestType,
  NodeLogStatus,
  NodeLogTriggerType,
  NodeType,
  ReasoningEffort,
  RemoteControlStatus,
  RepositoryRole,
  TaskStatus,
  UserRole,
  type BackupRun,
  type BackupSettings,
  type SystemSettings,
  type CurrentUser,
  type LlmAccount,
  type LlmProvider,
  type ManualRequest,
  type NodeItem,
  type NodeLog,
  type PendingOption,
  type Repository,
  type Task,
  type TaskCategory,
  type TaskLibraryPromptItem,
  type TaskNodeItem,
  type TaskRepository,
  type Template,
  type User,
} from "@/lib/types";

const CREATED_AT = "2026-10-25T10:00:00Z";

/** Варианты ревью плана — как их присылает backend (раздел 9.3). */
export const PLAN_OPTIONS: PendingOption[] = [
  { id: "accept_auto", label: "Принять план и продолжить автоматически" },
  { id: "accept_default", label: "Принять план, подтверждать каждое действие" },
  { id: "revise", label: "Доработать план" },
];

export function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: "t1",
    code: "RR-12345",
    title: "Экспорт отчётов в CSV",
    description: "",
    description_html: null,
    guide_url: null,
    jira_issue_url: null,
    status: TaskStatus.NEW,
    pipeline_id: "p1",
    llm_account_id: "acc1",
    current_llm_account_id: null,
    parent_task_id: null,
    use_parent_summary: false,
    session_id: null,
    current_permission_mode: null,
    auto_accept_plan: false,
    remote_control_status: RemoteControlStatus.UNAVAILABLE,
    scheduled_start_at: null,
    auto_start_enabled: false,
    last_failed_order_index: null,
    repo_cleaned_at: null,
    queue_priority: 100,
    ready_at: null,
    occupies_slot: false,
    launched_manually: false,
    chat_active: false,
    queue_position: null,
    created_by: "u1",
    created_at: CREATED_AT,
    updated_at: CREATED_AT,
    ...overrides,
  };
}

export function makeNodeLog(overrides: Partial<NodeLog> = {}): NodeLog {
  return {
    activity_expected_events: null,
    id: "log1",
    node_id: "n1",
    trigger_type: NodeLogTriggerType.PIPELINE,
    attempt_number: 1,
    rendered_prompt: null,
    llm_output_text: null,
    user_input_text: null,
    decision_output_offset: null,
    script_stdout: null,
    script_exit_code: null,
    error_message: null,
    llm_account_id: null,
    llm_model: null,
    reasoning_effort: null,
    llm_switch_reason: null,
    llm_context_compacted: false,
    status: NodeLogStatus.SUCCESS,
    pending_question: null,
    pending_plan_text: null,
    pending_options: null,
    started_at: CREATED_AT,
    finished_at: CREATED_AT,
    ...overrides,
  };
}

export function makeTaskNode(overrides: Partial<TaskNodeItem> = {}): TaskNodeItem {
  return {
    id: "tn1",
    node_id: "n1",
    order_index: 0,
    is_enabled: true,
    pause_after: false,
    name: "Реализация",
    node_type: NodeType.PLAIN_PROMPT,
    editable: true,
    is_custom: false,
    prompt_template: null,
    command_invocation: null,
    reasoning_effort: null,
    ...overrides,
  };
}

export function makeLibraryPrompt(
  overrides: Partial<TaskLibraryPromptItem> = {},
): TaskLibraryPromptItem {
  return {
    id: "lp1",
    node_id: "l1",
    name: "Ревью безопасности",
    node_type: NodeType.PLAIN_PROMPT,
    last_run_status: LibraryPromptRunStatus.NEVER_RUN,
    last_run_at: null,
    active_request_id: null,
    ...overrides,
  };
}

export function makeNode(overrides: Partial<NodeItem> = {}): NodeItem {
  return {
    id: "n1",
    pipeline_id: "p1",
    order_index: 0,
    name: "Реализация",
    description: null,
    node_type: NodeType.PLAIN_PROMPT,
    prompt_template: "Реализуй задачу {{task.code}}",
    command_invocation: null,
    script_language: null,
    script_content: null,
    docker_image: null,
    guide_url: null,
    is_skipped: false,
    pause_after: false,
    is_library_item: false,
    llm_output_last_n: null,
    reasoning_effort: null,
    is_archived: false,
    created_by: "u1",
    ...overrides,
  };
}

export function makeManualRequest(overrides: Partial<ManualRequest> = {}): ManualRequest {
  return {
    id: "mq1",
    request_type: ManualRequestType.FREEFORM_PROMPT,
    node_id: null,
    raw_prompt_text: "Проверь выгрузку на больших отчётах",
    status: ManualRequestStatus.QUEUED,
    requested_at: CREATED_AT,
    ...overrides,
  };
}

export function makeCurrentUser(overrides: Partial<CurrentUser> = {}): CurrentUser {
  return { id: "u1", email: "anna@example.com", role: UserRole.USER, ...overrides };
}

export function makeUser(overrides: Partial<User> = {}): User {
  return {
    id: "u1",
    email: "anna@example.com",
    git_user_name: null,
    git_user_email: null,
    os_username: "anna",
    role: UserRole.USER,
    is_active: true,
    created_at: CREATED_AT,
    ssh_public_key: null,
    ssh_key_fingerprint: null,
    ssh_key_last_used_at: null,
    jira_email: null,
    jira_token_set: false,
    ci_agent_provider: "openai",
    ci_agent_effort: "low",
    ci_agent_model: "gpt-6-luna",
    llm_switch_threshold_5h_pct: 93,
    llm_compact_on_switch: true,
    chat_auto_hide_days: 14,
    chat_start_llm_account_id: null,
    max_parallel_tasks: 3,
    archive_after_days: 14,
    cleanup_repos_after_days: 30,
    artifacts_retention_days: 90,
    ...overrides,
  };
}

export function makeLlmAccount(overrides: Partial<LlmAccount> = {}): LlmAccount {
  return {
    id: "acc1",
    label: "Claude Max — команда",
    provider: "anthropic",
    signed_in: true,
    default_model: "claude-opus-5-5",
    default_effort: ReasoningEffort.HIGH,
    switch_order: 0,
    status: LlmAccountStatus.ACTIVE,
    rate_limit_resets_at: null,
    usage_5h_pct: null,
    usage_week_pct: null,
    usage_5h_resets_at: null,
    usage_week_resets_at: null,
    usage_checked_at: null,
    created_by: "u1",
    limit_state: LlmLimitState.FREE,
    limit_state_until: null,
    active_tasks: 0,
    ...overrides,
  };
}

export function makeLlmProvider(overrides: Partial<LlmProvider> = {}): LlmProvider {
  return {
    id: "anthropic",
    label: "Claude (Anthropic)",
    reports_usage: true,
    plan_prompt_allowed: true,
    ...overrides,
  };
}

export function makeTemplate(overrides: Partial<Template> = {}): Template {
  return {
    id: "tpl1",
    name: "Python-сервис",
    files: { "CLAUDE.md": "# Правила проекта" },
    uploaded_file_paths: [],
    mcp_server_ids: [],
    created_by: "u1",
    ...overrides,
  };
}

export function makeRepository(overrides: Partial<Repository> = {}): Repository {
  return {
    id: "r1",
    name: "web-app",
    git_url: "git@gitlab.example.com:shop/web-app.git",
    default_branch: "master",
    default_template_id: null,
    git_credential_id: "cred1",
    ...overrides,
  };
}

export function makeTaskRepository(overrides: Partial<TaskRepository> = {}): TaskRepository {
  return {
    id: "tr1",
    repository_id: "r1",
    role: RepositoryRole.READ_WRITE,
    branch_name: "feature/RR-12345",
    base_branch: "master",
    pushed_at: null,
    merge_status: MergeStatus.NOT_PUSHED,
    rebase_requested_at: null,
    cloned_at: CREATED_AT,
    ...overrides,
  };
}

export function makeTaskCategory(overrides: Partial<TaskCategory> = {}): TaskCategory {
  return {
    id: "cat1",
    name: "Бэкенд",
    pipeline_id: null,
    auto_accept_plan: false,
    library_prompt_ids: [],
    queue_priority: 100,
    occupies_slot: false,
    created_by: "u1",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

export function makeBackupRun(overrides: Partial<BackupRun> = {}): BackupRun {
  return {
    status: BackupRunStatus.SUCCESS,
    started_at: "2026-11-11T00:00:00Z",
    finished_at: "2026-11-11T00:05:00Z",
    object_key: "Tracker/tracker-backup-20261111T000000Z.tar.gpg",
    size_bytes: 3 * 1024 * 1024,
    skipped_files: [],
    error_message: null,
    ...overrides,
  };
}

/** Настройки бэкапа в S3: всё заполнено, секреты сохранены, запусков ещё не было. */
export function makeSystemSettings(overrides: Partial<SystemSettings> = {}): SystemSettings {
  return {
    disk_build_reserve_gib: 3,
    disk_warning_gib: 10,
    disk_critical_gib: 5,
    disk_emergency_gib: 2,
    disk_recovery_gib: 10,
    disk_cleanup_interval_hours: 1,
    disk_build_cache_max_gib: 2,
    disk_stopped_container_hours: 24,
    task_session_retention_days: 180,
    chat_session_retention_days: 180,
    chat_history_retention_days: 180,
    session_temp_retention_hours: 24,
    test_memory_budget_mb: 3072,
    test_max_parallel_runs: 3,
    test_build_cache_ttl_hours: 24,
    default_timeout_seconds: 900,
    default_max_retries: 2,
    default_retry_base_delay_seconds: 10,
    night_window_start: "03:15:00",
    night_window_end: "07:00:00",
    agent_activity_limit_mb: 512,
    app_logs_retention_days: 30,
    test_logs_retention_hours: 48,
    chat_direct_history_days: 15,
    chat_hidden_direct_retention_days: 15,
    chat_hidden_thread_retention_days: 30,
    day_start_time: "08:00:00",
    llm_switch_threshold_week_pct: 98,
    llm_compact_min_context_chars: 12000,
    ...overrides,
  };
}

export function makeBackupSettings(overrides: Partial<BackupSettings> = {}): BackupSettings {
  return {
    enabled: true,
    endpoint: "https://s3.example.com",
    region: "ru-1",
    bucket: "tracker-backups",
    access_key: "AKEXAMPLE",
    secret_key_set: true,
    folder: "Tracker",
    retention_count: 7,
    passphrase_set: true,
    last_backup: null,
    last_verify: null,
    ...overrides,
  };
}

/** Раздел 15.8: сегодня — понедельник 16.11.2026, день начинается в 08:00. */
export function makeDailyCalendar(overrides: Partial<DailyCalendar> = {}): DailyCalendar {
  return {
    today: "2026-11-16",
    yesterday: "2026-11-15",
    tomorrow: "2026-11-17",
    history_days: [
      "2026-11-17",
      "2026-11-16",
      "2026-11-15",
      "2026-11-14",
      "2026-11-13",
      "2026-11-12",
      "2026-11-11",
      "2026-11-10",
      "2026-11-09",
    ],
    day_start_time: "08:00:00",
    ...overrides,
  };
}

export function makeDailyMarkedTask(overrides: Partial<DailyMarkedTask> = {}): DailyMarkedTask {
  return { id: "t1", code: "RR-1", title: "Задача", status: TaskStatus.IN_PROGRESS, fact: "worked", ...overrides };
}

export function makeDailyEvent(overrides: Partial<DailyEvent> = {}): DailyEvent {
  return {
    id: "e1",
    source: "manual",
    day: "2026-11-16",
    end_day: "2026-11-16",
    starts_at: null,
    ends_at: null,
    start_time: null,
    end_time: null,
    title: "Ревью кода",
    notes: null,
    hidden: false,
    ...overrides,
  };
}

export function makeDailyPlan(overrides: Partial<DailyPlan> = {}): DailyPlan {
  return {
    id: "p1",
    day: "2026-11-16",
    content: "Доброго всем утра!",
    created_at: "2026-11-16T05:10:00Z",
    updated_at: "2026-11-16T05:10:00Z",
    ...overrides,
  };
}

export function makeDailyTemplate(overrides: Partial<DailyTemplate> = {}): DailyTemplate {
  return {
    content: "Вчера:\n{{daily.yesterday}}",
    is_default: true,
    variables: ["daily.date", "daily.today", "daily.yesterday"],
    ...overrides,
  };
}

export function makeGoogleCalendarConnection(
  overrides: Partial<GoogleCalendarConnection> = {},
): GoogleCalendarConnection {
  return {
    google_email: "planner@example.com",
    status: "connected",
    calendar_ids: ["primary"],
    last_synced_at: "2026-11-16T05:00:00Z",
    last_error: null,
    ...overrides,
  };
}
