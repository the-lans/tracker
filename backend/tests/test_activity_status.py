"""
Служебный прогресс SDK и распознавание постоянного отказа аккаунта за HTTP 503.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from claude_agent_sdk import SystemMessage

from clients.claude_agent import ClaudeCodeSession
from services.activity_status import activity_status
from services.failure_classification import normalize_assistant_error
from tests.fakes import FakeClaudeAgentClient, FakeTurnRouter, make_result_message


class TestActivityStatus:
    @pytest.mark.parametrize(
        ("subtype", "data", "expected"),
        [
            ("init", {"api_key": "never-publish"}, "Сессия модели подключена"),
            ("status", {"status": "requesting"}, "Отправляю запрос к модели"),
            ("status", {"status": "compacting"}, "Сжимаю контекст сессии"),
            ("status", {"status": ["unexpected"]}, None),
            ("status", {"status": "private-value"}, None),
            ("session_state_changed", {"state": "private-value"}, None),
            (
                "api_retry",
                {"attempt": 1, "max_retries": 10, "error_status": 503, "retry_delay_ms": 612},
                "Повтор 1 из 10: запрос к модели · ошибка API HTTP 503 · пауза перед повтором 1 с",
            ),
            (
                "api_retry",
                {"attempt": 2, "max_retries": 10, "retry_delay_ms": 1108},
                "Повтор 2 из 10: запрос к модели · пауза перед повтором 2 с",
            ),
            (
                "api_retry",
                {"attempt": True, "error_status": "503", "error": "never-publish"},
                "Повторяю запрос к модели",
            ),
        ],
    )
    def test_allowed_fields(self, subtype: str, data: dict[str, Any], expected: str | None) -> None:
        assert activity_status(subtype, data) == expected

    async def test_sdk_delivery(self) -> None:
        events: list[dict[str, Any]] = []

        async def collect(event: dict[str, Any]) -> None:
            events.append(event)

        client = FakeClaudeAgentClient(
            messages_per_query=[
                [
                    SystemMessage(subtype="api_retry", data={"attempt": 1, "max_retries": 10}),
                    SystemMessage(subtype="api_retry", data={"attempt": 2, "max_retries": 10}),
                    SystemMessage(subtype="status", data={"status": "requesting"}),
                    make_result_message(),
                ]
            ]
        )
        result = await ClaudeCodeSession(client, on_activity=collect).send_and_collect_text(
            "Проверь"
        )
        assert not result.is_error
        assert [event["summary"] for event in events if event["kind"] == "status"] == [
            "Повтор 1 из 10: запрос к модели",
            "Повтор 2 из 10: запрос к модели",
            "Отправляю запрос к модели",
        ]
        assert events[-1]["kind"] == "turn_end"


class TestProxyAuthentication:
    @pytest.mark.parametrize(
        ("status", "message", "is_error", "expected"),
        [
            (503, "auth_unavailable account_on_hold", True, "authentication_failed"),
            (
                None,
                "API Error: 503 auth_unavailable account_on_hold",
                True,
                "authentication_failed",
            ),
            (503, "server_error", True, "unknown"),
            (503, "auth_unavailable: quota cooldown", True, "unknown"),
            (503, "account_on_hold", True, "unknown"),
            (500, "auth_unavailable account_on_hold", True, "unknown"),
            (503, "auth_unavailable account_on_hold", False, "unknown"),
        ],
    )
    def test_normalization(
        self, status: int | None, message: str, is_error: bool, expected: str
    ) -> None:
        result = dataclasses.replace(
            make_result_message(is_error=is_error),
            result=message,
            api_error_status=status,
        )
        assert normalize_assistant_error("unknown", result) == expected

    async def test_router_receives_auth_failure(self) -> None:
        router = FakeTurnRouter(transient=True)
        result = dataclasses.replace(
            make_result_message(is_error=True),
            result="auth_unavailable account_on_hold",
            api_error_status=503,
        )
        session = ClaudeCodeSession(
            FakeClaudeAgentClient(messages_per_query=[[result]]), router=router
        )
        turn = await session.send_and_collect_text("Проверь")
        assert router.errors == [(router.route_value, "authentication_failed")]
        assert turn.assistant_error == "authentication_failed" and turn.account_transient
