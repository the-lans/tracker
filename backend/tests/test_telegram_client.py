"""
Общий транспорт Telegram: ответы API, тайм-аут, отсутствие повторов и утечек токена.
"""

import http.client
import json
from unittest.mock import Mock

import pytest

from clients.telegram import MAX_RESPONSE_BYTES, TelegramClient, TelegramError

TOKEN = "123456:" + "x" * 30


class TestTelegramClient:
    @pytest.mark.parametrize(
        "status,body,error",
        [
            (200, b'{"ok":true}', None),
            (401, b"", "токен"),
            (403, b"", "право"),
            (400, b"", "канал"),
            (429, b"", "частоту"),
            (500, b"", "не подтвердил"),
            (200, b"not-json", "не подтвердил"),
            (200, b'{"ok":false}', "не подтвердил"),
            (302, b'{"ok":true}', "не подтвердил"),
            (200, b"x" * (MAX_RESPONSE_BYTES + 1), "не подтвердил"),
        ],
    )
    def test_delivery(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        body: bytes,
        error: str | None,
    ) -> None:
        connection = Mock()
        connection.getresponse.return_value.status = status
        connection.getresponse.return_value.read.return_value = body
        constructor = Mock(return_value=connection)
        monkeypatch.setattr(http.client, "HTTPSConnection", constructor)
        if error:
            with pytest.raises(TelegramError, match=error) as caught:
                TelegramClient(TOKEN).send_message("@saved", "Текст")
            assert TOKEN not in str(caught.value)
        else:
            TelegramClient(TOKEN).send_message("@saved", "Текст")
        constructor.assert_called_once_with("api.telegram.org", timeout=10)
        assert connection.request.call_args.args == ("POST", f"/bot{TOKEN}/sendMessage")
        payload = json.loads(connection.request.call_args.kwargs["body"])
        assert payload["chat_id"] == "@saved"
        assert payload["parse_mode"] == "HTML"
        connection.request.assert_called_once()
        connection.close.assert_called_once()

    def test_timeout_redacted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        connection = Mock()
        connection.request.side_effect = TimeoutError(TOKEN)
        monkeypatch.setattr(http.client, "HTTPSConnection", Mock(return_value=connection))
        with pytest.raises(TelegramError, match="не удалось|Не удалось") as caught:
            TelegramClient(TOKEN).send_message("@saved", "Текст")
        assert TOKEN not in str(caught.value)
        assert caught.value.__suppress_context__
        connection.request.assert_called_once()
        connection.close.assert_called_once()

    @pytest.mark.parametrize("method", ["get_me", "get_chat", "get_updates"])
    def test_read_methods(self, method: str, monkeypatch: pytest.MonkeyPatch) -> None:
        result = [{"update_id": 1}] if method == "get_updates" else {"id": 42}
        connection = Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = json.dumps(
            {"ok": True, "result": result}
        ).encode()
        monkeypatch.setattr(http.client, "HTTPSConnection", Mock(return_value=connection))
        client = TelegramClient(TOKEN)
        actual = client.get_chat("42") if method == "get_chat" else getattr(client, method)()
        assert actual == result
        args = connection.request.call_args.args
        assert args[1].endswith(
            {"get_me": "getMe", "get_chat": "getChat", "get_updates": "getUpdates"}[method]
        )
        payload = json.loads(connection.request.call_args.kwargs["body"])
        if method == "get_updates":
            assert payload == {"timeout": 0, "limit": 100}
            assert "offset" not in payload
        connection.close.assert_called_once()

    def test_bot_url(self) -> None:
        assert TelegramClient.bot_url("@notify_bot") == "https://t.me/notify_bot"
        assert (
            TelegramClient.bot_url("notify_bot", start_payload="tracker_test")
            == "https://t.me/notify_bot?start=tracker_test"
        )
        with pytest.raises(ValueError):
            TelegramClient.bot_url("notify_bot", start_payload="bad&payload")
        with pytest.raises(ValueError):
            TelegramClient.bot_url("https://unsafe.example")

    def test_recipient_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = TelegramClient(TOKEN)
        me = Mock(return_value={"username": "notify_bot"})
        chat = Mock(return_value={"type": "channel", "id": -10042})
        monkeypatch.setattr(client, "get_me", me)
        monkeypatch.setattr(client, "get_chat", chat)
        direct = client.resolve_recipient("-10042")
        assert direct.kind == "chat" and direct.value == "-10042"
        me.assert_not_called()
        bot = client.resolve_recipient("Notify_Bot")
        assert bot.kind == "bot" and bot.value == "@notify_bot"
        channel = client.resolve_recipient("@release")
        assert channel.kind == "chat" and channel.value == "@release"
        chat.assert_called_once_with("@release")
        chat.return_value = {"type": "private"}
        with pytest.raises(ValueError, match="не соответствует"):
            client.resolve_recipient("@different_bot")

    def test_full_update_queue(self) -> None:
        with pytest.raises(ValueError, match="Очередь обновлений"):
            TelegramClient.find_start_chat(
                [{} for _ in range(100)], "tracker_once", earliest=10, latest=20
            )
        recipient = TelegramClient.parse_recipient("@12345")
        assert recipient is not None and recipient.kind == "username"

    @pytest.mark.parametrize(
        "username,active_names,target,expected",
        [
            ("main_bot", ["main_bot", "alias_bot"], "@alias_bot", "@main_bot"),
            ("main_bot", ["ALIAS_BOT"], "@Alias_Bot", "@main_bot"),
            ("main_bot", [None, 42, "alias_bot"], "@alias_bot", "@main_bot"),
            (None, ["alias_bot"], "@alias_bot", "@alias_bot"),
            ("main_bot", None, "@MAIN_BOT", "@main_bot"),
        ],
    )
    def test_bot_names(
        self,
        *,
        monkeypatch: pytest.MonkeyPatch,
        username: str | None,
        active_names: object,
        target: str,
        expected: str,
    ) -> None:
        client = TelegramClient(TOKEN)
        monkeypatch.setattr(
            client,
            "get_me",
            Mock(return_value={"id": 111, "username": username, "active_usernames": active_names}),
        )
        chat = Mock(side_effect=TelegramError("getChat не поддерживает имя бота"))
        monkeypatch.setattr(client, "get_chat", chat)
        result = client.resolve_recipient(target)
        assert result.kind == "bot" and result.value == expected
        chat.assert_not_called()

    @pytest.mark.parametrize("active_names", [None, "other_bot", {"other_bot": True}, [None, 42]])
    def test_unverified_name(self, monkeypatch: pytest.MonkeyPatch, active_names: object) -> None:
        client = TelegramClient(TOKEN)
        monkeypatch.setattr(
            client,
            "get_me",
            Mock(return_value={"username": "main_bot", "active_usernames": active_names}),
        )
        chat = Mock(return_value={"id": 222, "type": "private"})
        monkeypatch.setattr(client, "get_chat", chat)
        with pytest.raises(ValueError, match="не соответствует"):
            client.resolve_recipient("@other_bot")
        chat.assert_called_once_with("@other_bot")
