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
