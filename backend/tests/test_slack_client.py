"""Контракт Slack и границы передачи пользовательского токена."""

from __future__ import annotations

import json

import httpx
import pytest

from clients.slack import SlackClient, SlackError, SlackSendUncertain


async def test_thread_pagination_and_send() -> None:
    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-token"
        payload = (
            json.loads(request.content) if request.method == "POST" else dict(request.url.params)
        )
        calls.append(payload)
        if request.url.path.endswith("conversations.replies"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [{"ts": "2" if payload.get("cursor") else "1"}],
                    "response_metadata": {"next_cursor": "" if payload.get("cursor") else "next"},
                },
            )
        return httpx.Response(200, json={"ok": True, "channel": "C1", "ts": "3"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SlackClient(token="test-token", http_client=http)
        messages = await client.messages("C1", thread_ts="1")
        await client.send(channel="C1", thread_ts="1", text="Ответ")
    assert [message["ts"] for message in messages] == ["1", "2"]
    assert calls[-1] == {"channel": "C1", "thread_ts": "1", "text": "Ответ"}


async def test_uncertain_send_is_not_reported_as_safe_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("lost", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SlackClient(token="secret", http_client=http)
        with pytest.raises(SlackSendUncertain):
            await client.send(channel="C1", thread_ts=None, text="Ответ")


async def test_external_file_and_redirect_never_receive_slack_token() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/file"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SlackClient(token="secret", http_client=http)
        with pytest.raises(SlackError):
            await client.download("https://evil.example/file")
        with pytest.raises(SlackError):
            await client.download("https://files.slack.com/file")
    assert calls == ["https://files.slack.com/file"]


async def test_file_size_is_bounded() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"12345"))
    ) as http:
        client = SlackClient(token="secret", http_client=http)
        with pytest.raises(SlackError, match="размер"):
            await client.download("https://files.slack.com/file", max_bytes=4)
