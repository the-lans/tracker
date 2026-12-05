"""
Контракт шаблонов и административного API уведомлений деплоя.
"""

import html
import http.client
from unittest.mock import Mock

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.telegram import TelegramClient
from services import deploy_telegram
from services.crypto import decrypt, encrypt
from services.deploy_templates import (
    DEFAULT_TEMPLATES,
    VARIABLES,
    render_template,
    validate_template,
)
from services.system_settings import get_system_settings

PATH = "/system-settings/deploy-telegram"
CONTEXT = {key: value[1] for key, value in VARIABLES.items()}
TOKEN = "123456:" + "x" * 30


class TestTemplates:
    def test_single_pass(
        self,
    ) -> None:
        context = {**CONTEXT, "COMMIT_MESSAGE": '<script>\n& {{RUN_NUMBER}} "quote" 🚀'}
        rendered = render_template(DEFAULT_TEMPLATES["start"], context)
        assert '<a href="' + context["RUN_URL"] + '">#1234</a>' in rendered
        assert "&lt;script&gt;\n&amp; {{RUN_NUMBER}} &quot;quote&quot; 🚀" in rendered
        assert "<script>" not in rendered

    def test_variables(
        self,
    ) -> None:
        assert render_template("{{FAILED_STAGE}}\nОткат: {{ROLLBACK_RESULT}}", {}) == ""
        assert render_template("{{STATUS}}; {{ROLLBACK_RESULT}}", {"STATUS": "Успех"}) == "Успех; "
        with pytest.raises(ValueError, match="Неизвестные переменные: SECRET"):
            validate_template("{{SECRET}}")

    def test_double_braces(self) -> None:
        assert render_template("Запуск {{RUN_NUMBER}}", {"RUN_NUMBER": "42"}) == "Запуск 42"
        assert render_template("{RUN_NUMBER}", {"RUN_NUMBER": "42"}) == "{RUN_NUMBER}"
        assert render_template("JSON: {example}; {{RUN_NUMBER}}", {"RUN_NUMBER": "42"}) == (
            "JSON: {example}; 42"
        )

    @pytest.mark.parametrize("message", ["🚀" * 10000, "<&" * 10000, "x" * 20000])
    def test_long_message(self, message: str) -> None:
        rendered = render_template(
            DEFAULT_TEMPLATES["failure"], {**CONTEXT, "COMMIT_MESSAGE": message}
        )
        assert len(rendered.encode("utf-16-le")) // 2 <= 4096
        assert CONTEXT["COMMIT_SHA"] in rendered
        assert CONTEXT["RUN_URL"] in rendered
        assert '<a href="' in rendered

    def test_literal_html(
        self,
    ) -> None:
        rendered = render_template(
            '<img src=x onerror="alert(1)"> [ссылка](javascript:alert)', CONTEXT
        )
        assert "<img" not in rendered
        assert "javascript:" not in rendered

    def test_visible_length(
        self,
    ) -> None:
        message = "&" * 2000
        rendered = render_template(
            DEFAULT_TEMPLATES["start"], {**CONTEXT, "COMMIT_MESSAGE": message}
        )
        assert "&amp;" * 2000 in rendered
        assert len(rendered) > 4096


class TestSettings:
    async def test_save_and_preview(
        self, admin_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        defaults = await admin_client.get(PATH)
        assert defaults.status_code == 200
        assert defaults.json()["templates"] == DEFAULT_TEMPLATES
        payload = {
            "enabled": True,
            "channel": "-10012345",
            "token": TOKEN,
            "templates": DEFAULT_TEMPLATES,
        }
        result = await admin_client.put(PATH, json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["token_set"] is True
        assert TOKEN not in result.text
        settings = await get_system_settings(db_session)
        assert decrypt(settings.deploy_telegram_token_encrypted or "") == TOKEN
        payload["token"] = ""
        await admin_client.put(PATH, json=payload)
        assert decrypt(settings.deploy_telegram_token_encrypted or "") == TOKEN
        preview = await admin_client.post(
            PATH + "/preview", json={"template": DEFAULT_TEMPLATES["failure"]}
        )
        assert preview.json()["html"] == render_template(DEFAULT_TEMPLATES["failure"], CONTEXT)
        assert html.escape(CONTEXT["COMMIT_SHA"]) in preview.json()["html"]
        cleared = await admin_client.put(PATH, json={**payload, "clear_token": True})
        assert cleared.json()["token_set"] is False

    async def test_unknown_variable(self, admin_client: AsyncClient) -> None:
        result = await admin_client.put(
            PATH, json={"templates": {**DEFAULT_TEMPLATES, "start": "{{SECRET}}"}}
        )
        assert result.status_code == 422
        assert "SECRET" in result.text
        result = await admin_client.post(PATH + "/preview", json={"template": "{{SECRET}}"})
        assert result.status_code == 422

    @pytest.mark.parametrize(
        "method,path,body",
        [
            ("GET", PATH, None),
            ("PUT", PATH, {}),
            ("GET", PATH + "/variables", None),
            ("POST", PATH + "/preview", {"template": "Пример"}),
            ("POST", PATH + "/test", {"template": "Пример"}),
        ],
    )
    async def test_admin_only(
        self, authed_client: AsyncClient, method: str, path: str, body: object
    ) -> None:
        assert (await authed_client.request(method, path, json=body)).status_code == 403


class TestTelegramCheck:
    @pytest.mark.parametrize("enabled", [False, True])
    async def test_send_current_template(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        enabled: bool,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.deploy_telegram_enabled = enabled
        settings.deploy_telegram_token_encrypted = encrypt(TOKEN)
        settings.deploy_telegram_channel = "@saved_channel"
        await db_session.commit()
        original = settings.deploy_telegram_templates
        send = Mock()
        monkeypatch.setattr(TelegramClient, "send_message", send)
        response = await admin_client.post(
            PATH + "/test", json={"template": "Новый текст {{RUN_NUMBER}} <test>"}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"sent": True}
        send.assert_called_once_with(
            "@saved_channel", "🧪 Тестовое уведомление\nНовый текст 1234 &lt;test&gt;"
        )
        await db_session.refresh(settings)
        assert settings.deploy_telegram_templates == original
        assert settings.deploy_telegram_enabled == enabled
        assert TOKEN not in response.text

    @pytest.mark.parametrize("token,channel", [(None, None), (TOKEN, None), (None, "@saved")])
    async def test_requires_saved_credentials(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        token: str | None,
        channel: str | None,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.deploy_telegram_token_encrypted = encrypt(token) if token else None
        settings.deploy_telegram_channel = channel
        await db_session.commit()
        send = Mock()
        monkeypatch.setattr(TelegramClient, "send_message", send)
        response = await admin_client.post(PATH + "/test", json={"template": "Проверка"})
        assert response.status_code == 422
        assert "Сначала сохраните" in response.text
        send.assert_not_called()

    async def test_invalid_template_does_not_send(
        self,
        admin_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        send = Mock()
        monkeypatch.setattr(TelegramClient, "send_message", send)
        for template in ("{{SECRET}}", "", "x" * 8001):
            response = await admin_client.post(PATH + "/test", json={"template": template})
            assert response.status_code == 422
        send.assert_not_called()

    async def test_delivery_error_response(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.deploy_telegram_token_encrypted = encrypt(TOKEN)
        settings.deploy_telegram_channel = "@saved"
        await db_session.commit()
        connection = Mock()
        connection.getresponse.return_value.status = 401
        connection.getresponse.return_value.read.return_value = TOKEN.encode()
        monkeypatch.setattr(http.client, "HTTPSConnection", Mock(return_value=connection))
        response = await admin_client.post(PATH + "/test", json={"template": "Проверка"})
        assert response.status_code == 502
        assert "токен" in response.json()["error"]["message"]
        assert TOKEN not in response.text

    async def test_unreadable_token(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.deploy_telegram_token_encrypted = "invalid-ciphertext"
        settings.deploy_telegram_channel = "@saved"
        await db_session.commit()
        send = Mock()
        monkeypatch.setattr(TelegramClient, "send_message", send)
        response = await admin_client.post(PATH + "/test", json={"template": "Проверка"})
        assert response.status_code == 422
        assert "Сохраните его заново" in response.text
        send.assert_not_called()

    def test_prefix_and_length(self) -> None:
        message = render_template("x" * 8000, CONTEXT, prefix=deploy_telegram.TEST_PREFIX)
        assert message.startswith(deploy_telegram.TEST_PREFIX)
        assert message.count(deploy_telegram.TEST_PREFIX) == 1
        assert len(message.encode("utf-16-le")) // 2 <= 4096
        assert CONTEXT["COMMIT_SHA"] in message
        assert CONTEXT["RUN_URL"] in message
