"""Контракт Slack и границы передачи пользовательского токена."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from clients.slack import SlackClient, SlackError, SlackSendUncertain
from services.slack_errors import EXPECTED_SCOPES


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


class TestSlackCapabilities:
    @pytest.mark.parametrize("scopes", [None, "", "users:read, chat:write"])
    async def test_identity_scopes(self, *, scopes: str | None) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"ok": True, "team_id": "T1", "user_id": "U1"},
                headers={} if scopes is None else {"x-oauth-scopes": scopes},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            identity = await SlackClient(token="token", http_client=http).identity()
        assert identity.scopes == (
            None if scopes is None else tuple(s.strip() for s in scopes.split(",") if s.strip())
        )

    def test_manifest_scopes(self) -> None:
        text = (
            (Path(__file__).parents[2] / "deploy/slack/app-manifest.yaml")
            .read_text()
            .split("settings:")[0]
        )
        scopes = {line.strip()[2:] for line in text.splitlines() if line.strip().startswith("- ")}
        assert EXPECTED_SCOPES == scopes

    @pytest.mark.parametrize("code", ["fatal_error", "internal_error", "request_timeout"])
    @pytest.mark.parametrize("sending", [False, True])
    async def test_uncertain_send(self, *, code: str, sending: bool) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"ok": False, "error": code})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = SlackClient(token="token", http_client=http)
            with pytest.raises(SlackError) as error:
                if sending:
                    await client.send(channel="C1", thread_ts=None, text="Ответ")
                else:
                    await client.messages("C1")
        if sending:
            assert isinstance(error.value, SlackSendUncertain)
            assert not error.value.is_transient
        else:
            assert error.value.is_transient
            assert error.value.slack_code == code
        assert len(calls) == 1

    @pytest.mark.parametrize("code", ["invalid_auth", "missing_scope", "channel_not_found"])
    async def test_permanent_body_error(self, *, code: str) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"ok": False, "error": code})
            )
        ) as http:
            with pytest.raises(SlackError) as error:
                await SlackClient(token="token", http_client=http).messages("C1")
        assert error.value.slack_code == code
        assert not error.value.is_transient


class TestConversationSearch:
    @pytest.mark.parametrize("mention_user_id", [None, "U1"])
    async def test_dm_filter(
        self,
        mention_user_id: str | None,
    ) -> None:
        queries: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "conversations.info":
                return httpx.Response(
                    200, json={"ok": True, "channel": {"id": "D1", "is_im": True, "user": "U2"}}
                )
            assert method == "search.messages"
            queries.append(request.url.params["query"])
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": {
                        "matches": [
                            {"ts": "1", "channel": {"id": "D1"}},
                            {"ts": "2", "channel": {"id": "D2"}},
                        ],
                        "paging": {"pages": 1},
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = SlackClient(token="test-token", http_client=http)
            result = await client.search_conversation(
                "D1", after_date="2026-11-20", mention_user_id=mention_user_id
            )
        mention = " <@U1>" if mention_user_id else ""
        assert queries == [f"in:<@U2>{mention} after:2026-11-20"]
        assert [item["ts"] for item in result] == ["1"]


class TestSearchWindows:
    @pytest.mark.parametrize("capped_pages", [False, True])
    @pytest.mark.parametrize("window_days", [None, 3, 5])
    async def test_large_archive(self, capped_pages: bool, window_days: int | None) -> None:
        rows: list[dict[str, Any]] = [
            {
                "ts": str(datetime(2026, 11, 20 + i // 6000, tzinfo=UTC).timestamp() + i),
                "channel": {"id": "C1"},
            }
            for i in range(10001)
        ]
        pages: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            page = int(params["page"])
            pages.append(page)
            query = params["query"].split()
            after = date.fromisoformat(next(x[6:] for x in query if x.startswith("after:")))
            before = next(
                (date.fromisoformat(x[7:]) for x in query if x.startswith("before:")), None
            )
            matches = [
                row
                for row in rows
                if datetime.fromtimestamp(float(row["ts"]), UTC).date() > after
                and (
                    before is None or datetime.fromtimestamp(float(row["ts"]), UTC).date() < before
                )
            ]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": {
                        "matches": matches[(page - 1) * 100 : page * 100],
                        "total": len(matches),
                        "paging": {
                            "page": page,
                            "pages": min(100, (len(matches) + 99) // 100)
                            if capped_pages
                            else (len(matches) + 99) // 100,
                        },
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = SlackClient(token="test-token", http_client=http)
            if window_days is None:
                found = await client.search_messages(query="in:general", after_date="2026-11-19")
            else:
                after = date(2026, 11, 19)
                found = await client._search_window(
                    query="in:general", after=after, before=after + timedelta(days=window_days)
                )
        assert len(found) == len({row["ts"] for row in found}) == 10001
        assert {row["ts"] for row in found} == {row["ts"] for row in rows}
        assert max(pages) <= 100

    @pytest.mark.parametrize("reset_page", [False, True])
    async def test_incomplete_search(self, reset_page: bool) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            page = int(request.url.params["page"])
            assert page <= 100
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": {
                        "matches": [{"ts": "1", "channel": {"id": "C1"}}],
                        "paging": {
                            "page": 1 if reset_page else page,
                            "pages": 2 if reset_page else 101,
                        },
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = SlackClient(token="test-token", http_client=http)
            with pytest.raises(SlackError) as error:
                await client.search_messages(query="in:general", after_date="1970-01-01")
        assert error.value.is_transient


class TestSlackFileUpload:
    @pytest.mark.parametrize("receipt_in_complete", [False, True])
    async def test_upload_once(
        self,
        *,
        receipt_in_complete: bool,
    ) -> None:

        calls: list[str] = []
        shares = {"private": {"C1": [{"ts": "123.45"}]}}

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            calls.append(method)
            if request.url.path.startswith("/upload/"):
                assert "authorization" not in request.headers
                assert request.content == b"file bytes"
                return httpx.Response(200, text="OK")
            assert request.headers["authorization"] == "Bearer token"
            if method == "files.getUploadURLExternal":
                assert request.method == "POST"
                assert parse_qs(request.content.decode()) == {
                    "filename": ["report.txt"],
                    "length": ["10"],
                }
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "file_id": "F1",
                        "upload_url": "https://files.slack.com/upload/v1/file",
                    },
                )
            if method == "files.completeUploadExternal":
                payload = json.loads(request.content)
                assert payload == {
                    "files": [{"id": "F1", "title": "report.txt"}],
                    "channel_id": "C1",
                    "thread_ts": "100.1",
                    "initial_comment": "Ответ",
                }
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "files": [
                            {"id": "F1", **({"shares": shares} if receipt_in_complete else {})}
                        ],
                    },
                )
            assert method == "files.info"
            return httpx.Response(200, json={"ok": True, "file": {"id": "F1", "shares": shares}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            result = await SlackClient(token="token", http_client=http).send_files(
                channel="C1", thread_ts="100.1", text="Ответ", files=[("report.txt", b"file bytes")]
            )
        assert result["ts"] == "123.45"
        assert calls.count("files.completeUploadExternal") == 1
        assert "chat.postMessage" not in calls

    async def test_uncertain_share(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            calls.append(method)
            if method == "files.getUploadURLExternal":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "file_id": "F1",
                        "upload_url": "https://files.slack.com/upload/v1/file",
                    },
                )
            if request.url.path.startswith("/upload/"):
                return httpx.Response(200)
            raise httpx.ReadTimeout("response lost", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(SlackSendUncertain):
                await SlackClient(token="token", http_client=http).send_files(
                    channel="C1", thread_ts=None, text="", files=[("file.txt", b"data")]
                )
        assert calls.count("files.completeUploadExternal") == 1
