"""Диагностика модели сохраняет причину и не раскрывает секреты."""

from clients.agent_types import TurnPayload, TurnResult
from services.chat_generation_errors import generation_failure


class TestChatGenerationErrors:
    def test_safe_details(
        self,
    ) -> None:
        result = TurnResult(
            "",
            TurnPayload(
                session_id="session",
                is_error=True,
                api_error_status=503,
                result=(
                    "Selected model is at capacity. hidden-value "
                    "Authorization: Bearer abcdef\npassword=secret\n" + "x" * 4000
                ),
            ),
            assistant_error="server_overloaded",
        )
        message = generation_failure(result, secrets=("hidden-value",))
        assert "Выбранная модель перегружена" in message
        assert "server_overloaded" in message
        assert "HTTP: 503" in message
        assert "Selected model is at capacity" in message
        assert len(message) <= 2000
        for secret in ("hidden-value", "abcdef", "secret"):
            assert secret not in message

    def test_empty_response_has_explanation(
        self,
    ) -> None:
        message = generation_failure(TurnResult("", TurnPayload(session_id="session")), secrets=())
        assert message == "Модель не смогла завершить ответ."
