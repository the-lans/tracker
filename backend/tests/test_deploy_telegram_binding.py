"""
Одноразовая привязка личного чата и отправка по сохранённому ID.
"""

import time
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.telegram import TelegramClient
from services.crypto import encrypt
from services.system_settings import get_system_settings

PATH = "/system-settings/deploy-telegram"
TOKEN = "123456:" + "x" * 30


@pytest.fixture
async def bot(admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(TelegramClient, "get_me", Mock(return_value={"username": "notify_bot"}))
    response = await admin_client.put(
        PATH, json={"enabled": True, "channel": "@notify_bot", "token": TOKEN}
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


def start_update(url: str, chat_id: int = 42) -> dict[str, Any]:
    payload = parse_qs(urlsplit(url).query)["start"][0]
    return {
        "message": {
            "text": "/start " + payload,
            "date": int(time.time()),
            "chat": {"id": chat_id, "type": "private", "username": "tester"},
            "from": {"id": chat_id, "is_bot": False},
        }
    }


class TestBinding:
    async def test_link_and_send(
        self,
        bot: dict[str, Any],
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert bot["bot_url"] == "https://t.me/notify_bot"
        assert bot["binding_url"].startswith("https://t.me/notify_bot?start=tracker_")
        assert not bot["linked"]
        assert (await get_system_settings(db_session)).deploy_telegram_channel is None
        updates = Mock(return_value=[start_update(bot["binding_url"])])
        send = Mock()
        monkeypatch.setattr(TelegramClient, "get_updates", updates)
        monkeypatch.setattr(TelegramClient, "send_message", send)
        response = await admin_client.post(PATH + "/binding/confirm")
        assert response.status_code == 200, response.text
        assert response.json()["linked"]
        assert response.json()["binding_url"] is None
        assert response.json()["chat_username"] == "tester"
        assert response.json()["channel"] == "@notify_bot"
        settings = await get_system_settings(db_session)
        assert settings.deploy_telegram_channel == "42"
        assert "code" not in (settings.deploy_telegram_binding or {})
        await admin_client.post(PATH + "/binding/confirm")
        assert updates.call_count == 1
        response = await admin_client.post(PATH + "/test", json={"template": "Проверка"})
        assert response.status_code == 200
        send.assert_called_once_with("42", "🧪 Тестовое уведомление\nПроверка")

    async def test_new_link_preserves_recipient(
        self,
        bot: dict[str, Any],
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        updates = Mock(return_value=[start_update(bot["binding_url"])])
        monkeypatch.setattr(TelegramClient, "get_updates", updates)
        await admin_client.post(PATH + "/binding/confirm")
        before = (await get_system_settings(db_session)).deploy_telegram_channel
        renewed = await admin_client.post(PATH + "/binding/start")
        assert renewed.status_code == 200
        assert renewed.json()["linked"]
        assert renewed.json()["chat_username"] == "tester"
        assert renewed.json()["binding_url"] != bot["binding_url"]
        assert (await get_system_settings(db_session)).deploy_telegram_channel == before == "42"
        # Старый start не подтверждает новую ссылку и не изменяет текущего получателя.
        unchanged = await admin_client.post(PATH + "/binding/confirm")
        assert unchanged.json()["binding_url"] == renewed.json()["binding_url"]
        assert (await get_system_settings(db_session)).deploy_telegram_channel == "42"

    async def test_old_code_and_expiration(
        self,
        bot: dict[str, Any],
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refreshed = await admin_client.post(PATH + "/binding/start")
        assert refreshed.status_code == 200
        assert refreshed.json()["binding_url"] != bot["binding_url"]
        updates = Mock(return_value=[start_update(bot["binding_url"])])
        monkeypatch.setattr(TelegramClient, "get_updates", updates)
        response = await admin_client.post(PATH + "/binding/confirm")
        assert not response.json()["linked"]
        settings = await get_system_settings(db_session)
        settings.deploy_telegram_binding = {
            **(settings.deploy_telegram_binding or {}),
            "expires_at": 0,
        }
        await db_session.commit()
        updates.reset_mock()
        assert (await admin_client.post(PATH + "/binding/confirm")).status_code == 422
        updates.assert_not_called()
        response = await admin_client.post(PATH + "/test", json={"template": "Проверка"})
        assert response.status_code == 422

    async def test_ambiguous_link(
        self, bot: dict[str, Any], admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            TelegramClient,
            "get_updates",
            Mock(
                return_value=[
                    start_update(bot["binding_url"], 42),
                    start_update(bot["binding_url"], 43),
                ]
            ),
        )
        response = await admin_client.post(PATH + "/binding/confirm")
        assert response.status_code == 422
        assert "нескольких чатах" in response.json()["error"]["message"]

    async def test_save_and_switch(
        self,
        bot: dict[str, Any],
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            TelegramClient, "get_updates", Mock(return_value=[start_update(bot["binding_url"])])
        )
        await admin_client.post(PATH + "/binding/confirm")
        response = await admin_client.put(PATH, json={"channel": "@NOTIFY_BOT"})
        assert response.status_code == 200
        assert response.json()["linked"]
        assert (await get_system_settings(db_session)).deploy_telegram_channel == "42"
        response = await admin_client.put(
            PATH, json={"channel": "@notify_bot", "token": "123456:" + "y" * 30}
        )
        assert response.status_code == 200
        assert not response.json()["linked"]
        response = await admin_client.put(PATH, json={"channel": "-100123"})
        assert response.status_code == 200
        assert response.json()["bot_username"] is None
        settings = await get_system_settings(db_session)
        assert settings.deploy_telegram_channel == "-100123"
        assert settings.deploy_telegram_binding is None

    async def test_wrong_bot_and_admin(
        self, admin_client: AsyncClient, authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(TelegramClient, "get_me", Mock(return_value={"username": "other_bot"}))
        monkeypatch.setattr(TelegramClient, "get_chat", Mock(return_value={"type": "private"}))
        assert (
            await admin_client.put(PATH, json={"channel": "@notify_bot", "token": TOKEN})
        ).status_code == 422

    @pytest.mark.parametrize("endpoint", ["start", "confirm"])
    async def test_admin_only(self, authed_client: AsyncClient, endpoint: str) -> None:
        assert (await authed_client.post(PATH + "/binding/" + endpoint)).status_code == 403

    @pytest.mark.parametrize("mutation", ["bot", "group", "sender", "date", "missing_date"])
    def test_invalid_start(self, mutation: str) -> None:
        update = start_update("https://t.me/notify_bot?start=tracker_known")
        message = update["message"]
        message["date"] = 15
        if mutation == "bot":
            message["from"]["is_bot"] = True
        if mutation == "group":
            message["chat"]["type"] = "group"
        if mutation == "sender":
            message["from"]["id"] = 99
        if mutation == "date":
            message["date"] = 9
        if mutation == "missing_date":
            del message["date"]
        assert (
            TelegramClient.find_start_chat([update], "tracker_known", earliest=10, latest=20)
            is None
        )

    async def test_legacy_bot(
        self, admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.deploy_telegram_channel = "@notify_bot"
        settings.deploy_telegram_token_encrypted = encrypt(TOKEN)
        await db_session.commit()
        lookup = Mock(return_value={"id": 111, "username": "notify_bot"})
        monkeypatch.setattr(TelegramClient, "get_me", lookup)
        result = await admin_client.put(PATH, json={"channel": "@notify_bot"})
        assert result.status_code == 200, result.text
        assert result.json()["bot_username"] == "@notify_bot"
        assert result.json()["binding_url"]
        assert not result.json()["linked"]
        lookup.assert_called_once()
        assert (await get_system_settings(db_session)).deploy_telegram_channel is None

    @pytest.mark.parametrize("changed_field", ["channel", "clear_channel", "token"])
    async def test_stale_binding(
        self,
        bot: dict[str, Any],
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        changed_field: str,
    ) -> None:
        monkeypatch.setattr(
            TelegramClient, "get_updates", Mock(return_value=[start_update(bot["binding_url"])])
        )
        assert (await admin_client.post(PATH + "/binding/confirm")).status_code == 200
        settings = await get_system_settings(db_session)
        if changed_field == "channel":
            settings.deploy_telegram_channel = "-10099"
        elif changed_field == "clear_channel":
            settings.deploy_telegram_channel = None
        else:
            settings.deploy_telegram_token_encrypted = encrypt("123456:" + "y" * 30)
        await db_session.commit()
        result = (await admin_client.get(PATH)).json()
        assert result["channel"] == settings.deploy_telegram_channel
        assert result["bot_username"] is None
        assert result["chat_username"] is None
        assert result["binding_url"] is None
        assert not result["linked"]
        for action in ("start", "confirm"):
            assert (await admin_client.post(PATH + "/binding/" + action)).status_code == 422
        result = await admin_client.put(PATH, json={"channel": result["channel"]})
        assert result.status_code == 200
        settings = await get_system_settings(db_session)
        assert settings.deploy_telegram_bot_username is None
        assert settings.deploy_telegram_binding is None

    async def test_alias_binding(
        self,
        admin_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            TelegramClient,
            "get_me",
            Mock(
                return_value={
                    "id": 111,
                    "is_bot": True,
                    "first_name": "Notify",
                    "username": "notify_bot",
                    "active_usernames": ["notify_bot", "alias_bot"],
                }
            ),
        )
        lookup = Mock(side_effect=AssertionError("Имя собственного бота не требует getChat"))
        monkeypatch.setattr(TelegramClient, "get_chat", lookup)
        saved = await admin_client.put(PATH, json={"channel": "@ALIAS_BOT", "token": TOKEN})
        assert saved.status_code == 200, saved.text
        assert saved.json()["channel"] == "@notify_bot"
        assert saved.json()["bot_username"] == "@notify_bot"
        url = saved.json()["binding_url"]
        assert url.startswith("https://t.me/notify_bot?start=tracker_")
        monkeypatch.setattr(TelegramClient, "get_updates", Mock(return_value=[start_update(url)]))
        confirmed = await admin_client.post(PATH + "/binding/confirm")
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["linked"]
        assert (await get_system_settings(db_session)).deploy_telegram_channel == "42"
        send = Mock()
        monkeypatch.setattr(TelegramClient, "send_message", send)
        result = await admin_client.post(PATH + "/test", json={"template": "Проверка"})
        assert result.status_code == 200, result.text
        send.assert_called_once_with("42", "🧪 Тестовое уведомление\nПроверка")
        lookup.assert_not_called()
