"""Таблица `system_settings` — «Системные настройки» админки (раздел 15.5 ТЗ)."""

from __future__ import annotations

from datetime import time

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.models.users import (
    MAX_LLM_SWITCH_THRESHOLD_PCT,
    MAX_RETENTION_DAYS,
    MIN_LLM_SWITCH_THRESHOLD_PCT,
    MIN_RETENTION_DAYS,
)

# Единственная строка настроек инстанса.
SYSTEM_SETTINGS_ROW_ID = 1
DEFAULT_AGENT_ACTIVITY_LIMIT_MB = 512
MIN_AGENT_ACTIVITY_LIMIT_MB = 1
MAX_AGENT_ACTIVITY_LIMIT_MB = 1_048_576
MIN_CHAT_RETENTION_DAYS = 1
MAX_CHAT_RETENTION_DAYS = 3650
DEFAULT_CHAT_DIRECT_HISTORY_DAYS = 15
DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS = 15
DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS = 30
# Раздел 14.4: ночное окно по московскому времени.
DEFAULT_NIGHT_WINDOW_START = time(3, 15)
DEFAULT_NIGHT_WINDOW_END = time(7, 0)
# Раздел 15.8: день «Дейли» начинается в это время по Москве.
DEFAULT_DAY_START_TIME = time(8, 0)
# Раздел 20.4: папка в бакете и число хранимых копий по умолчанию.
DEFAULT_BACKUP_FOLDER = "Tracker"
DEFAULT_BACKUP_RETENTION_COUNT = 7
MIN_BACKUP_RETENTION_COUNT = 1
MAX_BACKUP_RETENTION_COUNT = 365
# Раздел 17.2: сколько дней хранится журнал `app_logs`; 0 — бессрочно.
DEFAULT_APP_LOGS_RETENTION_DAYS = 30
DEFAULT_TEST_LOGS_RETENTION_HOURS = 48
# Раздел 19.7: недельный расход аккаунта, с которого задача уходит на другой аккаунт.
DEFAULT_LLM_WEEK_THRESHOLD_PCT = 98
# Раздел 19.7: меньше стольких символов в промтах и ответах сессии сжимать контекст незачем.
DEFAULT_LLM_COMPACT_MIN_CONTEXT_CHARS = 12_000
MAX_LLM_COMPACT_MIN_CONTEXT_CHARS = 10_000_000


class SystemSettings(Base):
    """
    Значения по умолчанию для новых нод и раннеров script-нод, интеграции:
    GitLab (адрес и токен API — настройки системы, а не переменные окружения
    задач: в промты и скрипты они не попадают, раздел 15.5, 19.4) и адрес
    Jira (раздел 15.6: сервер, к которому обращается импорт задач, выбирает
    администратор, личный токен — в профиле пользователя).
    Резервное копирование в S3 (раздел 20.4): хранилище, папка, число копий
    и пароль шифрования. Срок хранения журнала `app_logs` (раздел 17.2) и
    начало дня «Дейли» (раздел 15.8).

    Одна строка на инстанс: `id` всегда равен `SYSTEM_SETTINGS_ROW_ID`.
    """

    __tablename__ = "system_settings"

    disk_build_reserve_gib: Mapped[int] = mapped_column(sa.Integer, default=3, server_default="3")
    disk_warning_gib: Mapped[int] = mapped_column(sa.Integer, default=10, server_default="10")
    disk_critical_gib: Mapped[int] = mapped_column(sa.Integer, default=5, server_default="5")
    disk_emergency_gib: Mapped[int] = mapped_column(sa.Integer, default=2, server_default="2")
    disk_recovery_gib: Mapped[int] = mapped_column(sa.Integer, default=10, server_default="10")
    disk_cleanup_interval_hours: Mapped[int] = mapped_column(
        sa.Integer, default=1, server_default="1"
    )
    disk_build_cache_max_gib: Mapped[int] = mapped_column(sa.Integer, default=2, server_default="2")
    disk_stopped_container_hours: Mapped[int] = mapped_column(
        sa.Integer, default=24, server_default="24"
    )
    task_session_retention_days: Mapped[int] = mapped_column(
        sa.Integer, default=180, server_default="180"
    )
    chat_session_retention_days: Mapped[int] = mapped_column(
        sa.Integer, default=180, server_default="180"
    )
    chat_history_retention_days: Mapped[int] = mapped_column(
        sa.Integer, default=180, server_default="180"
    )
    session_temp_retention_hours: Mapped[int] = mapped_column(
        sa.Integer, default=24, server_default="24"
    )

    test_memory_budget_mb: Mapped[int] = mapped_column(
        sa.Integer, default=3072, server_default="3072"
    )
    test_max_parallel_runs: Mapped[int] = mapped_column(sa.Integer, default=3, server_default="3")
    test_build_cache_ttl_hours: Mapped[int] = mapped_column(
        sa.Integer, default=24, server_default="24"
    )

    agent_activity_limit_mb: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_AGENT_ACTIVITY_LIMIT_MB,
        server_default=str(DEFAULT_AGENT_ACTIVITY_LIMIT_MB),
    )

    __table_args__ = (
        sa.CheckConstraint(
            "test_logs_retention_hours BETWEEN 0 AND 8760",
            name="ck_test_logs_retention_hours",
        ),
        sa.CheckConstraint(
            "disk_build_reserve_gib BETWEEN 1 AND 1024", name="ck_disk_build_reserve_gib"
        ),
        sa.CheckConstraint("disk_warning_gib BETWEEN 1 AND 1024", name="ck_disk_warning_gib"),
        sa.CheckConstraint("disk_critical_gib BETWEEN 1 AND 1024", name="ck_disk_critical_gib"),
        sa.CheckConstraint("disk_emergency_gib BETWEEN 1 AND 1024", name="ck_disk_emergency_gib"),
        sa.CheckConstraint("disk_recovery_gib BETWEEN 1 AND 1024", name="ck_disk_recovery_gib"),
        sa.CheckConstraint(
            "disk_cleanup_interval_hours BETWEEN 1 AND 168", name="ck_disk_cleanup_interval_hours"
        ),
        sa.CheckConstraint(
            "disk_build_cache_max_gib BETWEEN 1 AND 1024", name="ck_disk_build_cache_max_gib"
        ),
        sa.CheckConstraint(
            "disk_stopped_container_hours BETWEEN 1 AND 8760",
            name="ck_disk_stopped_container_hours",
        ),
        sa.CheckConstraint(
            "task_session_retention_days BETWEEN 0 AND 3650", name="ck_task_session_retention_days"
        ),
        sa.CheckConstraint(
            "chat_session_retention_days BETWEEN 0 AND 3650", name="ck_chat_session_retention_days"
        ),
        sa.CheckConstraint(
            "chat_history_retention_days BETWEEN 0 AND 3650", name="ck_chat_history_retention_days"
        ),
        sa.CheckConstraint(
            "session_temp_retention_hours BETWEEN 1 AND 8760",
            name="ck_session_temp_retention_hours",
        ),
        sa.CheckConstraint(
            "disk_emergency_gib < disk_critical_gib "
            "AND disk_critical_gib < disk_warning_gib "
            "AND disk_recovery_gib >= disk_warning_gib",
            name="ck_disk_threshold_order",
        ),
        sa.CheckConstraint("test_memory_budget_mb BETWEEN 1024 AND 1048576", name="ck_test_budget"),
        sa.CheckConstraint("test_max_parallel_runs BETWEEN 1 AND 3", name="ck_test_parallel"),
        sa.CheckConstraint(
            "test_build_cache_ttl_hours BETWEEN 1 AND 8760", name="ck_test_cache_hours"
        ),
        sa.CheckConstraint(
            f"agent_activity_limit_mb BETWEEN {MIN_AGENT_ACTIVITY_LIMIT_MB} "
            f"AND {MAX_AGENT_ACTIVITY_LIMIT_MB}",
            name="ck_activity_limit_positive",
        ),
        sa.CheckConstraint(
            "chat_direct_history_days BETWEEN "
            f"{MIN_CHAT_RETENTION_DAYS} AND {MAX_CHAT_RETENTION_DAYS}",
            name="ck_settings_chat_history_days",
        ),
        sa.CheckConstraint(
            "chat_hidden_direct_retention_days BETWEEN "
            f"{MIN_CHAT_RETENTION_DAYS} AND {MAX_CHAT_RETENTION_DAYS}",
            name="ck_settings_chat_hidden_direct_days",
        ),
        sa.CheckConstraint(
            "chat_hidden_thread_retention_days BETWEEN "
            f"{MIN_CHAT_RETENTION_DAYS} AND {MAX_CHAT_RETENTION_DAYS}",
            name="ck_settings_chat_hidden_thread_days",
        ),
        sa.CheckConstraint(f"id = {SYSTEM_SETTINGS_ROW_ID}", name="ck_system_settings_single_row"),
        sa.CheckConstraint(
            "backup_retention_count BETWEEN "
            f"{MIN_BACKUP_RETENTION_COUNT} AND {MAX_BACKUP_RETENTION_COUNT}",
            name="ck_system_settings_backup_retention_count",
        ),
        sa.CheckConstraint(
            f"app_logs_retention_days BETWEEN {MIN_RETENTION_DAYS} AND {MAX_RETENTION_DAYS}",
            name="ck_system_settings_app_logs_retention_days",
        ),
        sa.CheckConstraint(
            "llm_switch_threshold_week_pct BETWEEN "
            f"{MIN_LLM_SWITCH_THRESHOLD_PCT} AND {MAX_LLM_SWITCH_THRESHOLD_PCT}",
            name="ck_system_settings_llm_switch_threshold_week_pct",
        ),
        sa.CheckConstraint(
            f"llm_compact_min_context_chars BETWEEN 0 AND {MAX_LLM_COMPACT_MIN_CONTEXT_CHARS}",
            name="ck_system_settings_llm_compact_min_context_chars",
        ),
    )

    chat_direct_history_days: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_CHAT_DIRECT_HISTORY_DAYS,
        server_default=str(DEFAULT_CHAT_DIRECT_HISTORY_DAYS),
    )

    chat_hidden_direct_retention_days: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS,
        server_default=str(DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS),
    )
    chat_hidden_thread_retention_days: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS,
        server_default=str(DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, default=SYSTEM_SETTINGS_ROW_ID)
    default_timeout_seconds: Mapped[int] = mapped_column(sa.Integer)
    default_max_retries: Mapped[int] = mapped_column(sa.Integer)
    default_retry_base_delay_seconds: Mapped[int] = mapped_column(sa.Integer)
    # Не используются: образ script-ноды без `docker_image` — стандартный
    # (`services/nodes/script.py::DEFAULT_RUNNER_IMAGES`). Столбцы остаются в
    # БД до следующего релиза (ТЗ 20.6): ими пользуется предыдущая версия.
    default_runner_image_python: Mapped[str] = mapped_column(sa.String)
    default_runner_image_bash: Mapped[str] = mapped_column(sa.String)
    # `gitlab_url`, `gitlab_token_encrypted` остаются в БД до следующего релиза
    # (ТЗ 20.6), но не используются: доступ к GitLab API — в `git_credentials`.
    jira_url: Mapped[str | None] = mapped_column(sa.String)
    night_window_start: Mapped[time] = mapped_column(
        sa.Time,
        default=DEFAULT_NIGHT_WINDOW_START,
        server_default=DEFAULT_NIGHT_WINDOW_START.isoformat(timespec="minutes"),
    )
    night_window_end: Mapped[time] = mapped_column(
        sa.Time,
        default=DEFAULT_NIGHT_WINDOW_END,
        server_default=DEFAULT_NIGHT_WINDOW_END.isoformat(timespec="minutes"),
    )
    day_start_time: Mapped[time] = mapped_column(
        sa.Time,
        default=DEFAULT_DAY_START_TIME,
        server_default=DEFAULT_DAY_START_TIME.isoformat(timespec="minutes"),
    )
    # Раздел 20.4: резервное копирование в S3. Секреты — зашифрованы
    # (services/crypto.py), API их не возвращает.
    backup_enabled: Mapped[bool] = mapped_column(
        sa.Boolean,
        default=False,
        server_default=sa.false(),
    )
    backup_s3_endpoint: Mapped[str | None] = mapped_column(sa.String)
    backup_s3_region: Mapped[str | None] = mapped_column(sa.String)
    backup_s3_bucket: Mapped[str | None] = mapped_column(sa.String)
    backup_s3_access_key: Mapped[str | None] = mapped_column(sa.String)
    backup_s3_secret_key_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    backup_s3_folder: Mapped[str] = mapped_column(
        sa.String,
        default=DEFAULT_BACKUP_FOLDER,
        server_default=DEFAULT_BACKUP_FOLDER,
    )
    backup_retention_count: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_BACKUP_RETENTION_COUNT,
        server_default=str(DEFAULT_BACKUP_RETENTION_COUNT),
    )
    backup_passphrase_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    test_logs_retention_hours: Mapped[int] = mapped_column(
        sa.Integer, default=DEFAULT_TEST_LOGS_RETENTION_HOURS, server_default="48"
    )
    app_logs_retention_days: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_APP_LOGS_RETENTION_DAYS,
        server_default=str(DEFAULT_APP_LOGS_RETENTION_DAYS),
    )
    # Раздел 19.7: порог недельного расхода — один для всех пользователей и аккаунтов
    # (порог 5-часового окна у каждого пользователя свой, в профиле).
    llm_switch_threshold_week_pct: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_LLM_WEEK_THRESHOLD_PCT,
        server_default=str(DEFAULT_LLM_WEEK_THRESHOLD_PCT),
    )
    # Раздел 19.7: при смене аккаунта контекст короче этого (символов в промтах и
    # ответах текущей сессии) не сжимается; 0 — сжимать при любой истории.
    llm_compact_min_context_chars: Mapped[int] = mapped_column(
        sa.Integer,
        default=DEFAULT_LLM_COMPACT_MIN_CONTEXT_CHARS,
        server_default=str(DEFAULT_LLM_COMPACT_MIN_CONTEXT_CHARS),
    )

    deploy_telegram_enabled: Mapped[bool] = mapped_column(
        sa.Boolean, default=False, server_default=sa.false()
    )
    deploy_telegram_waiting_enabled: Mapped[bool] = mapped_column(
        sa.Boolean, default=True, server_default=sa.true()
    )
    deploy_telegram_channel: Mapped[str | None] = mapped_column(sa.String)
    deploy_telegram_token_encrypted: Mapped[str | None] = mapped_column(sa.Text)
    deploy_telegram_templates: Mapped[dict[str, str] | None] = mapped_column(sa.JSON)
    # channel остаётся фактическим адресатом для совместимости отправителя деплоя.
    deploy_telegram_bot_username: Mapped[str | None] = mapped_column(sa.String)
    deploy_telegram_binding: Mapped[dict[str, object] | None] = mapped_column(sa.JSON)
