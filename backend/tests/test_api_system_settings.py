"""«Системные настройки» и их применение к новым нодам (раздел 15.5 ТЗ)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from db.models.enums import NodeType, ScriptLanguage
from services.system_settings import (
    get_jira_url,
    resolve_execution_settings,
)

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

_SETTINGS = {
    "disk_build_reserve_gib": 3,
    "disk_warning_gib": 10,
    "disk_critical_gib": 5,
    "disk_emergency_gib": 2,
    "disk_recovery_gib": 10,
    "disk_cleanup_interval_hours": 1,
    "disk_build_cache_max_gib": 2,
    "disk_stopped_container_hours": 24,
    "task_session_retention_days": 180,
    "chat_session_retention_days": 180,
    "chat_history_retention_days": 180,
    "session_temp_retention_hours": 24,
    "test_memory_budget_mb": 3072,
    "test_max_parallel_runs": 3,
    "test_build_cache_ttl_hours": 24,
    "agent_activity_limit_mb": 512,
    "chat_direct_history_days": 15,
    "default_timeout_seconds": 900,
    "default_max_retries": 2,
    "default_retry_base_delay_seconds": 10,
    "night_window_start": "02:30:00",
    "night_window_end": "06:45:00",
    "app_logs_retention_days": 60,
    "test_logs_retention_hours": 48,
    "day_start_time": "09:30:00",
    "llm_switch_threshold_week_pct": 90,
    "llm_compact_min_context_chars": 5000,
    "chat_hidden_direct_retention_days": 10,
    "chat_hidden_thread_retention_days": 20,
}


class TestSystemSettings:
    async def test_defaults_then_update(self, admin_client: AsyncClient) -> None:
        initial = await admin_client.get("/system-settings")
        assert initial.status_code == 200
        assert initial.json()["default_timeout_seconds"] == 600
        assert initial.json()["app_logs_retention_days"] == 30
        assert initial.json()["day_start_time"] == "08:00:00"
        assert initial.json()["llm_switch_threshold_week_pct"] == 98
        assert initial.json()["llm_compact_min_context_chars"] == 12000
        assert "default_runner_image_python" not in initial.json()
        assert "default_runner_image_bash" not in initial.json()

        updated = await admin_client.put("/system-settings", json=_SETTINGS)

        assert updated.status_code == 200
        assert (await admin_client.get("/system-settings")).json() == _SETTINGS

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("test_memory_budget_mb", 0),
            ("test_max_parallel_runs", 4),
            ("test_max_parallel_runs", 0),
            ("test_build_cache_ttl_hours", 0),
            ("default_timeout_seconds", 0),
            ("default_max_retries", 11),
            ("default_retry_base_delay_seconds", -1),
            ("test_logs_retention_hours", -1),
            ("test_logs_retention_hours", 8761),
            ("test_logs_retention_hours", 1.5),
            ("test_logs_retention_hours", None),
            ("app_logs_retention_days", -1),
            ("app_logs_retention_days", 3651),
            ("app_logs_retention_days", None),
            ("day_start_time", None),
            ("day_start_time", "25:00"),
            ("llm_switch_threshold_week_pct", 0),
            ("llm_switch_threshold_week_pct", 101),
            ("llm_switch_threshold_week_pct", None),
            ("chat_direct_history_days", 0),
            ("chat_direct_history_days", 3651),
            ("chat_direct_history_days", None),
            ("chat_hidden_direct_retention_days", 0),
            ("chat_hidden_direct_retention_days", 3651),
            ("chat_hidden_thread_retention_days", 0),
            ("chat_hidden_thread_retention_days", None),
            ("llm_compact_min_context_chars", -1),
            ("llm_compact_min_context_chars", 10_000_001),
            ("llm_compact_min_context_chars", None),
        ],
    )
    async def test_rejects_out_of_range(
        self,
        admin_client: AsyncClient,
        field: str,
        value: Any,
    ) -> None:
        response = await admin_client.put("/system-settings", json={**_SETTINGS, field: value})

        assert response.status_code == 422

    async def test_compaction_always(self, admin_client: AsyncClient) -> None:
        response = await admin_client.put(
            "/system-settings",
            json={**_SETTINGS, "llm_compact_min_context_chars": 0},
        )

        assert response.status_code == 200
        assert response.json()["llm_compact_min_context_chars"] == 0

    async def test_app_logs_forever(self, admin_client: AsyncClient) -> None:
        response = await admin_client.put(
            "/system-settings",
            json={**_SETTINGS, "app_logs_retention_days": 0},
        )

        assert response.json()["app_logs_retention_days"] == 0

    async def test_update_is_admin_only(self, authed_client: AsyncClient) -> None:
        assert (await authed_client.get("/system-settings")).status_code == 200
        response = await authed_client.put("/system-settings", json=_SETTINGS)

        assert response.status_code == 403


class TestExecutionPolicy:
    async def test_taken_from_settings(
        self, admin_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await admin_client.put("/system-settings", json=_SETTINGS)

        response = await admin_client.post(
            "/nodes",
            json={
                "name": "Скрипт",
                "description": "d",
                "node_type": NodeType.SCRIPT.value,
                "script_language": ScriptLanguage.BASH.value,
                "script_content": "echo hi",
            },
        )

        assert response.status_code == 201, response.text
        body = response.json()
        assert not {"timeout_seconds", "max_retries", "retry_base_delay_seconds"} & body.keys()
        settings = await resolve_execution_settings(db_session)
        assert (
            settings.timeout_seconds,
            settings.max_retries,
            settings.retry_base_delay_seconds,
        ) == (900, 2, 10)
        # Образ раннера выбирается при запуске, а не записывается в ноду.
        assert body["docker_image"] is None

    async def test_explicit_values_cannot_override_admin(
        self, admin_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await admin_client.put("/system-settings", json=_SETTINGS)

        response = await admin_client.post(
            "/nodes",
            json={
                "name": "Промт",
                "description": "d",
                "node_type": NodeType.PLAIN_PROMPT.value,
                "prompt_template": "x",
                "timeout_seconds": 30,
                "max_retries": 1,
            },
        )

        assert response.status_code == 201, response.text
        assert not {"timeout_seconds", "max_retries"} & response.json().keys()
        settings = await resolve_execution_settings(db_session)
        assert (settings.timeout_seconds, settings.max_retries) == (900, 2)
        assert response.json()["docker_image"] is None


class TestIntegrations:
    async def test_only_jira(self, admin_client: AsyncClient) -> None:
        """
        Доступ к GitLab API — в учётных данных Git: прежние поля не принимаются и не отдаются.
        """
        response = await admin_client.put(
            "/system-settings/integrations",
            json={"gitlab_url": "https://gitlab.example.com", "gitlab_token": "glpat-example"},
        )

        assert response.json() == {"jira_url": None}
        assert (await admin_client.get("/system-settings/integrations")).json() == {
            "jira_url": None,
        }

    async def test_jira_url_saved(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
    ) -> None:
        response = await admin_client.put(
            "/system-settings/integrations",
            json={"jira_url": "https://jira.example.com/"},
        )

        assert response.json()["jira_url"] == "https://jira.example.com"
        assert await get_jira_url(db_session) == "https://jira.example.com"

    @pytest.mark.parametrize("method", ["get", "put"])
    async def test_admin_only(self, authed_client: AsyncClient, method: str) -> None:
        if method == "get":
            response = await authed_client.get("/system-settings/integrations")
        else:
            response = await authed_client.put("/system-settings/integrations", json={})
        assert response.status_code == 403


@pytest.mark.parametrize("hours", [0, 24, 48, 8760])
async def test_test_log_retention_setting(admin_client: AsyncClient, hours: int) -> None:
    initial = await admin_client.get("/system-settings")
    assert initial.json()["test_logs_retention_hours"] == 48
    response = await admin_client.put(
        "/system-settings", json={**_SETTINGS, "test_logs_retention_hours": hours}
    )
    assert response.status_code == 200
    assert (await admin_client.get("/system-settings")).json()["test_logs_retention_hours"] == hours
