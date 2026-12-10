"""
Системные настройки, интеграции и резервное копирование в S3 (разделы 15.5, 20.4).
"""

from __future__ import annotations

import uuid
from datetime import datetime, time

from pydantic import BaseModel, ConfigDict, Field

from api.schemas.common import HTTP_URL_PATTERN, MaxRetries, RetryBaseDelaySeconds, TimeoutSeconds
from db.models.enums import BackupRunStatus
from db.models.settings import (
    DEFAULT_AGENT_ACTIVITY_LIMIT_MB,
    DEFAULT_BACKUP_FOLDER,
    DEFAULT_BACKUP_RETENTION_COUNT,
    DEFAULT_CHAT_DIRECT_HISTORY_DAYS,
    DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS,
    DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS,
    MAX_AGENT_ACTIVITY_LIMIT_MB,
    MAX_BACKUP_RETENTION_COUNT,
    MAX_CHAT_RETENTION_DAYS,
    MAX_LLM_COMPACT_MIN_CONTEXT_CHARS,
    MIN_AGENT_ACTIVITY_LIMIT_MB,
    MIN_BACKUP_RETENTION_COUNT,
    MIN_CHAT_RETENTION_DAYS,
)
from db.models.users import (
    MAX_LLM_SWITCH_THRESHOLD_PCT,
    MAX_RETENTION_DAYS,
    MIN_LLM_SWITCH_THRESHOLD_PCT,
    MIN_RETENTION_DAYS,
)
from services.backup.settings import (
    MAX_ACCESS_KEY_LENGTH,
    MAX_FOLDER_LENGTH,
    MAX_PASSPHRASE_LENGTH,
)

_MAX_BACKUP_FIELD_LENGTH = 255


class SystemSettingsBody(BaseModel):
    test_memory_budget_mb: int = Field(default=3072, ge=1024, le=1048576)
    test_max_parallel_runs: int = Field(default=3, ge=1, le=3)
    test_build_cache_ttl_hours: int = Field(default=24, ge=1, le=8760)

    agent_activity_limit_mb: int = Field(
        default=DEFAULT_AGENT_ACTIVITY_LIMIT_MB,
        ge=MIN_AGENT_ACTIVITY_LIMIT_MB,
        le=MAX_AGENT_ACTIVITY_LIMIT_MB,
    )
    model_config = ConfigDict(from_attributes=True)

    chat_direct_history_days: int = Field(
        default=DEFAULT_CHAT_DIRECT_HISTORY_DAYS,
        ge=MIN_CHAT_RETENTION_DAYS,
        le=MAX_CHAT_RETENTION_DAYS,
    )
    chat_hidden_direct_retention_days: int = Field(
        default=DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS,
        ge=MIN_CHAT_RETENTION_DAYS,
        le=MAX_CHAT_RETENTION_DAYS,
    )
    chat_hidden_thread_retention_days: int = Field(
        default=DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS,
        ge=MIN_CHAT_RETENTION_DAYS,
        le=MAX_CHAT_RETENTION_DAYS,
    )
    default_timeout_seconds: TimeoutSeconds
    default_max_retries: MaxRetries
    default_retry_base_delay_seconds: RetryBaseDelaySeconds
    # Раздел 14.4: ночное окно по московскому времени.
    night_window_start: time
    night_window_end: time
    # Раздел 17.2: сколько дней хранится журнал `app_logs`; 0 — бессрочно.
    app_logs_retention_days: int = Field(ge=MIN_RETENTION_DAYS, le=MAX_RETENTION_DAYS)
    # Раздел 15.8: начало дня «Дейли» по московскому времени.
    day_start_time: time
    # Раздел 19.7: недельный расход, с которого задача уходит на другой аккаунт.
    llm_switch_threshold_week_pct: int = Field(
        ge=MIN_LLM_SWITCH_THRESHOLD_PCT,
        le=MAX_LLM_SWITCH_THRESHOLD_PCT,
    )
    # Раздел 19.7: короче этого контекст при смене аккаунта не сжимается; 0 — всегда сжимать.
    llm_compact_min_context_chars: int = Field(ge=0, le=MAX_LLM_COMPACT_MIN_CONTEXT_CHARS)


class IntegrationsResponse(BaseModel):
    """
    Раздел 15.5: доступ к GitLab API задаётся в учётных данных Git, здесь — только Jira.
    """

    jira_url: str | None


class IntegrationsUpdateRequest(BaseModel):
    # Раздел 15.6: сервер Jira, к которому обращается импорт задач.
    jira_url: str | None = Field(default=None, pattern=HTTP_URL_PATTERN)


class LibraryUsageResponse(BaseModel):
    """Раздел 15.5: в скольких задачах используется промт библиотеки."""

    node_id: uuid.UUID
    task_count: int


class BackupRunResponse(BaseModel):
    """Раздел 20.4: итог последнего бэкапа или проверки восстановления."""

    model_config = ConfigDict(from_attributes=True)

    status: BackupRunStatus
    started_at: datetime
    finished_at: datetime | None
    object_key: str | None
    size_bytes: int | None
    skipped_files: list[dict[str, str]]
    error_message: str | None


class BackupSettingsResponse(BaseModel):
    """Раздел 15.5: настройки бэкапа в S3; секреты — только признак «задан»."""

    enabled: bool
    endpoint: str | None
    region: str | None
    bucket: str | None
    access_key: str | None
    secret_key_set: bool
    folder: str
    retention_count: int
    passphrase_set: bool
    last_backup: BackupRunResponse | None
    last_verify: BackupRunResponse | None


class BackupSettingsUpdateRequest(BaseModel):
    """Пустой секрет или пароль — оставить сохранённый."""

    enabled: bool
    endpoint: str | None = Field(default=None, max_length=_MAX_BACKUP_FIELD_LENGTH)
    region: str | None = Field(default=None, max_length=_MAX_BACKUP_FIELD_LENGTH)
    bucket: str | None = Field(default=None, max_length=_MAX_BACKUP_FIELD_LENGTH)
    access_key: str | None = Field(default=None, max_length=MAX_ACCESS_KEY_LENGTH)
    secret_key: str | None = Field(default=None, max_length=MAX_ACCESS_KEY_LENGTH)
    folder: str = Field(default=DEFAULT_BACKUP_FOLDER, max_length=MAX_FOLDER_LENGTH)
    retention_count: int = Field(
        default=DEFAULT_BACKUP_RETENTION_COUNT,
        ge=MIN_BACKUP_RETENTION_COUNT,
        le=MAX_BACKUP_RETENTION_COUNT,
    )
    passphrase: str | None = Field(default=None, max_length=MAX_PASSPHRASE_LENGTH)


class BackupConnectionCheckResponse(BaseModel):
    ok: bool
    message: str
