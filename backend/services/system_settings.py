"""
«Системные настройки» админки (раздел 15.5 ТЗ): значения по умолчанию для
выполнения — общий таймаут и политика retry.

Таймаут и retry читаются при запуске операции: изменение действует со
следующего запуска, без пересохранения объектов. Образ
раннера в ноду не записывается: если у script-ноды он не задан явно, образ
берётся из стандартных образов в коде по её текущему языку — так смена
языка в редакторе не оставляет ноду в чужом раннере.

Здесь же — ночное окно воркера очереди (раздел 14.4): его начало задаёт и
расписание `dispatch_night_tasks`. И интеграция с GitLab: адрес и токен API (раздел 16.2,
`sync_gitlab_merge_status`). Это настройки системы, а не переменные
окружения: в промты и script-контейнеры они не попадают (раздел 19.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app_logging.config import get_logger
from db.models.enums import NodeType, ScriptLanguage
from db.models.settings import (
    DEFAULT_AGENT_ACTIVITY_LIMIT_MB,
    DEFAULT_CHAT_DIRECT_HISTORY_DAYS,
    DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS,
    DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS,
    DEFAULT_LLM_COMPACT_MIN_CONTEXT_CHARS,
    DEFAULT_LLM_WEEK_THRESHOLD_PCT,
    SYSTEM_SETTINGS_ROW_ID,
    SystemSettings,
)
from services.nodes.script import DEFAULT_RUNNER_IMAGES
from services.periodic_tasks import set_night_dispatch_schedule
from services.task_queue import night_window_cron, validate_night_window

if TYPE_CHECKING:
    from datetime import time

    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.pipelines import Node

logger = get_logger("system_settings")

# Прежние константы кода — значения строки, если её ещё нет.
DEFAULT_NODE_TIMEOUT_SECONDS = 600
DEFAULT_NODE_MAX_RETRIES = 3
DEFAULT_NODE_RETRY_BASE_DELAY_SECONDS = 5


@dataclass(frozen=True, slots=True)
class SystemSettingsValues:
    default_timeout_seconds: int
    default_max_retries: int
    default_retry_base_delay_seconds: int
    # Раздел 14.4: ночное окно по московскому времени, общее для всех.
    night_window_start: time
    night_window_end: time
    # Раздел 17.2: срок хранения журнала `app_logs`.
    app_logs_retention_days: int
    # Раздел 15.8: начало дня «Дейли» по Москве; с ночным окном не связано.
    day_start_time: time
    # Раздел 19.7: недельный расход, с которого задача уходит на другой аккаунт.
    llm_switch_threshold_week_pct: int
    # Раздел 19.7: короче этого контекст при смене аккаунта не сжимается.
    llm_compact_min_context_chars: int
    disk_build_reserve_gib: int = 3
    disk_warning_gib: int = 10
    disk_critical_gib: int = 5
    disk_emergency_gib: int = 2
    disk_recovery_gib: int = 10
    disk_cleanup_interval_hours: int = 1
    disk_build_cache_max_gib: int = 2
    disk_stopped_container_hours: int = 24
    task_session_retention_days: int = 180
    chat_session_retention_days: int = 180
    chat_history_retention_days: int = 180
    session_temp_retention_hours: int = 24
    test_memory_budget_mb: int = 3072
    test_max_parallel_runs: int = 3
    test_build_cache_ttl_hours: int = 24
    test_logs_retention_hours: int = 48
    agent_activity_limit_mb: int = DEFAULT_AGENT_ACTIVITY_LIMIT_MB
    chat_direct_history_days: int = DEFAULT_CHAT_DIRECT_HISTORY_DAYS
    chat_hidden_direct_retention_days: int = DEFAULT_CHAT_HIDDEN_DIRECT_RETENTION_DAYS
    chat_hidden_thread_retention_days: int = DEFAULT_CHAT_HIDDEN_THREAD_RETENTION_DAYS


@dataclass(frozen=True, slots=True)
class ExecutionSettings:
    timeout_seconds: int
    max_retries: int
    retry_base_delay_seconds: int


async def get_system_settings(db_session: AsyncSession) -> SystemSettings:
    """Строка настроек; создаётся со значениями по умолчанию, если её нет."""
    settings = await db_session.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID)
    if settings is not None:
        return settings
    settings = SystemSettings(
        id=SYSTEM_SETTINGS_ROW_ID,
        default_timeout_seconds=DEFAULT_NODE_TIMEOUT_SECONDS,
        default_max_retries=DEFAULT_NODE_MAX_RETRIES,
        default_retry_base_delay_seconds=DEFAULT_NODE_RETRY_BASE_DELAY_SECONDS,
        # Устаревшие столбцы NOT NULL: заполняются для предыдущей версии при откате.
        default_runner_image_python=DEFAULT_RUNNER_IMAGES[ScriptLanguage.PYTHON],
        default_runner_image_bash=DEFAULT_RUNNER_IMAGES[ScriptLanguage.BASH],
    )
    db_session.add(settings)
    await db_session.commit()
    return settings


async def update_system_settings(
    db_session: AsyncSession,
    *,
    values: SystemSettingsValues,
) -> SystemSettings:
    validate_night_window(start=values.night_window_start, end=values.night_window_end)
    settings = await get_system_settings(db_session)
    if settings.night_window_start != values.night_window_start:
        await set_night_dispatch_schedule(
            db_session,
            crontab_expression=night_window_cron(values.night_window_start),
        )
    settings.night_window_start = values.night_window_start
    settings.night_window_end = values.night_window_end
    settings.default_timeout_seconds = values.default_timeout_seconds
    settings.default_max_retries = values.default_max_retries
    settings.default_retry_base_delay_seconds = values.default_retry_base_delay_seconds
    settings.disk_build_reserve_gib = values.disk_build_reserve_gib
    settings.disk_warning_gib = values.disk_warning_gib
    settings.disk_critical_gib = values.disk_critical_gib
    settings.disk_emergency_gib = values.disk_emergency_gib
    settings.disk_recovery_gib = values.disk_recovery_gib
    settings.disk_cleanup_interval_hours = values.disk_cleanup_interval_hours
    settings.disk_build_cache_max_gib = values.disk_build_cache_max_gib
    settings.disk_stopped_container_hours = values.disk_stopped_container_hours
    settings.task_session_retention_days = values.task_session_retention_days
    settings.chat_session_retention_days = values.chat_session_retention_days
    settings.chat_history_retention_days = values.chat_history_retention_days
    settings.session_temp_retention_hours = values.session_temp_retention_hours
    settings.test_memory_budget_mb = values.test_memory_budget_mb
    settings.test_max_parallel_runs = values.test_max_parallel_runs
    settings.test_build_cache_ttl_hours = values.test_build_cache_ttl_hours
    settings.agent_activity_limit_mb = values.agent_activity_limit_mb
    settings.app_logs_retention_days = values.app_logs_retention_days
    settings.test_logs_retention_hours = values.test_logs_retention_hours
    settings.chat_direct_history_days = values.chat_direct_history_days
    settings.chat_hidden_direct_retention_days = values.chat_hidden_direct_retention_days
    settings.chat_hidden_thread_retention_days = values.chat_hidden_thread_retention_days
    settings.day_start_time = values.day_start_time
    settings.llm_switch_threshold_week_pct = values.llm_switch_threshold_week_pct
    settings.llm_compact_min_context_chars = values.llm_compact_min_context_chars
    await db_session.commit()
    logger.info("system_settings_updated")
    return settings


async def resolve_execution_settings(db_session: AsyncSession) -> ExecutionSettings:
    """
    Текущая системная политика: перечитывается и в долгоживущей сессии воркера.
    """
    settings = await db_session.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID, populate_existing=True)
    return ExecutionSettings(
        timeout_seconds=settings.default_timeout_seconds
        if settings
        else DEFAULT_NODE_TIMEOUT_SECONDS,
        max_retries=settings.default_max_retries if settings else DEFAULT_NODE_MAX_RETRIES,
        retry_base_delay_seconds=settings.default_retry_base_delay_seconds
        if settings
        else DEFAULT_NODE_RETRY_BASE_DELAY_SECONDS,
    )


async def get_llm_week_threshold(db_session: AsyncSession) -> int:
    """
    Раздел 19.7: порог недельного расхода для всех аккаунтов; перечитывается и в
    долгоживущей сессии воркера. Нет строки настроек — значение по умолчанию.
    """
    settings = await db_session.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID, populate_existing=True)
    return settings.llm_switch_threshold_week_pct if settings else DEFAULT_LLM_WEEK_THRESHOLD_PCT


async def get_llm_compact_min_context_chars(db_session: AsyncSession) -> int:
    """
    Раздел 19.7: минимум контекста (символов) для сжатия при смене аккаунта;
    перечитывается и в долгоживущей сессии воркера.
    """
    settings = await db_session.get(SystemSettings, SYSTEM_SETTINGS_ROW_ID, populate_existing=True)
    return (
        settings.llm_compact_min_context_chars
        if settings
        else DEFAULT_LLM_COMPACT_MIN_CONTEXT_CHARS
    )


async def resolve_runner_image(db_session: AsyncSession, node: Node) -> str | None:
    """Образ раннера для запуска script-ноды; для остальных типов — `None`."""
    if node.node_type is not NodeType.SCRIPT or node.script_language is None:
        return None
    if node.docker_image:
        return node.docker_image
    return DEFAULT_RUNNER_IMAGES[node.script_language]


async def get_jira_url(db_session: AsyncSession) -> str | None:
    """Раздел 15.6: адрес сервера Jira для импорта задач; `None` — не задан."""
    return (await get_system_settings(db_session)).jira_url


async def update_integrations(
    db_session: AsyncSession,
    *,
    jira_url: str | None,
) -> SystemSettings:
    """Раздел 15.5: адрес Jira; доступ к GitLab API — в учётных данных Git."""
    settings = await get_system_settings(db_session)
    settings.jira_url = jira_url.rstrip("/") if jira_url else None
    await db_session.commit()
    logger.info(
        "integrations_updated",
        jira_url_set=settings.jira_url is not None,
    )
    return settings
