"""Slack Web API от имени подключённого пользователя."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from app_logging.config import get_logger
from services.errors import ExternalServiceError

logger = get_logger("slack_client")

SLACK_API = "https://slack.com/api/"
TIMEOUT_SECONDS = 20.0
MAX_FILE_BYTES = 100 * 1024 * 1024
FILE_RECEIPT_ATTEMPTS = 4
FILE_RECEIPT_DELAY_SECONDS = 0.25
_TRANSIENT_ERROR_CODES = frozenset({"fatal_error", "internal_error", "request_timeout"})


class SlackError(ExternalServiceError):
    """Ответ Slack, который можно безопасно показать без токена и текста переписки."""

    def __init__(self, code: str, *, transient: bool = False, retry_after: int | None = None):
        super().__init__(f"Ошибка Slack: {code}", is_transient=transient)
        self.slack_code = code
        self.retry_after = retry_after


class SlackSendUncertain(SlackError):
    """Slack мог принять сообщение, но клиент не получил достоверного ответа."""

    def __init__(self) -> None:
        super().__init__("результат отправки неизвестен; проверьте Slack перед повтором")


@dataclass(frozen=True, slots=True)
class SlackIdentity:
    team_id: str
    user_id: str
    scopes: tuple[str, ...] | None = None


def _slack_file_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        return (
            parts.scheme == "https"
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
            and (host == "slack.com" or host.endswith(".slack.com"))
        )
    except ValueError:
        return False


class SlackClient:
    def __init__(self, *, token: str, http_client: httpx.AsyncClient) -> None:
        self._token = token
        self._client = http_client
        self._scopes: tuple[str, ...] | None = None
        self._conversations: dict[str, dict[str, Any]] = {}

    async def call(
        self,
        method: str,
        data: Mapping[str, Any],
        *,
        sending: bool = False,
        form_post: bool = False,
    ) -> dict[str, Any]:
        for attempt in range(3):
            try:
                if sending or form_post:
                    response = await self._client.post(
                        f"{SLACK_API}{method}",
                        data=dict(data) if form_post else None,
                        json=None if form_post else dict(data),
                        headers={"Authorization": f"Bearer {self._token}"},
                        follow_redirects=False,
                    )
                else:
                    response = await self._client.get(
                        f"{SLACK_API}{method}",
                        params=dict(data),
                        headers={"Authorization": f"Bearer {self._token}"},
                        follow_redirects=False,
                    )
            except httpx.TransportError as exc:
                logger.warning(
                    "slack_api_transport_failed", method=method, error_type=type(exc).__name__
                )
                if sending:
                    raise SlackSendUncertain() from exc
                raise SlackError("сервис недоступен", transient=True) from exc
            if response.status_code != 429 or sending or attempt == 2:
                break
            retry = response.headers.get("Retry-After", "")
            await asyncio.sleep(min(int(retry), 120) if retry.isdigit() else 1)
        if response.status_code == 429:
            raw = response.headers.get("Retry-After", "")
            raise SlackError(
                "превышен лимит запросов",
                transient=True,
                retry_after=int(raw) if raw.isdigit() else None,
            )
        if response.status_code >= 500 and sending:
            raise SlackSendUncertain()
        if response.status_code >= 400:
            raise SlackError(f"HTTP {response.status_code}", transient=response.status_code >= 500)
        if method == "auth.test":
            raw_scopes = response.headers.get("x-oauth-scopes")
            self._scopes = (
                tuple(s.strip() for s in raw_scopes.split(",") if s.strip())
                if raw_scopes is not None
                else None
            )
        try:
            body = response.json()
        except ValueError as exc:
            if sending:
                raise SlackSendUncertain() from exc
            raise SlackError("некорректный ответ", transient=True) from exc
        if not isinstance(body, dict) or not isinstance(body.get("ok"), bool):
            if sending:
                raise SlackSendUncertain()
            raise SlackError("некорректный ответ", transient=True)
        if not body["ok"]:
            code = body.get("error")
            logger.warning(
                "slack_api_failed",
                method=method,
                slack_code=code if isinstance(code, str) else "unknown",
                channel_id=data.get("channel"),
                thread_ts=data.get("ts"),
            )
            transient = isinstance(code, str) and code in _TRANSIENT_ERROR_CODES
            if sending and transient:
                raise SlackSendUncertain()
            raise SlackError(
                code if isinstance(code, str) else "неизвестная ошибка", transient=transient
            )
        return body

    async def user_info(self, user_id: str) -> dict[str, Any]:
        data = await self.call("users.info", {"user": user_id})
        user = data.get("user")
        if not isinstance(user, dict) or user.get("id") != user_id:
            raise SlackError("некорректный профиль пользователя")
        return user

    async def conversation_info(self, channel_id: str) -> dict[str, Any]:
        data = await self.call("conversations.info", {"channel": channel_id})
        channel = data.get("channel")
        if not isinstance(channel, dict) or channel.get("id") != channel_id:
            raise SlackError("некорректный профиль диалога")
        return channel

    async def emoji_catalog(self) -> dict[str, Any]:
        data = await self.call("emoji.list", {})
        catalog = data.get("emoji")
        if not isinstance(catalog, dict):
            raise SlackError("некорректный каталог emoji")
        return catalog

    async def message_snapshot(self, *, channel: str, timestamp: str) -> dict[str, Any]:
        data = await self.call(
            "reactions.get", {"channel": channel, "timestamp": timestamp, "full": True}
        )
        message = data.get("message")
        if (
            data.get("type") != "message"
            or data.get("channel") != channel
            or not isinstance(message, dict)
            or message.get("ts") != timestamp
        ):
            raise SlackError("некорректный снимок сообщения", transient=True)
        return message

    async def identity(self) -> SlackIdentity:
        data = await self.call("auth.test", {})
        team, user = data.get("team_id"), data.get("user_id")
        if not isinstance(team, str) or not isinstance(user, str):
            raise SlackError("неполный ответ auth.test")
        return SlackIdentity(team_id=team, user_id=user, scopes=self._scopes)

    async def messages(
        self, channel: str, *, thread_ts: str | None = None, oldest: str | None = None
    ) -> list[dict[str, Any]]:
        """Загружает все страницы истории диалога или ответов треда."""
        method = "conversations.replies" if thread_ts else "conversations.history"
        params: dict[str, Any] = {"channel": channel, "limit": 100}
        if thread_ts:
            params["ts"] = thread_ts
        if oldest:
            params["oldest"] = oldest
        messages: list[dict[str, Any]] = []
        seen: set[str] = set()
        while True:
            data = await self.call(method, params)
            items = data.get("messages")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise SlackError("некорректный список сообщений")
            messages.extend(items)
            metadata = data.get("response_metadata") or {}
            cursor = metadata.get("next_cursor", "") if isinstance(metadata, dict) else ""
            if not cursor:
                return messages
            if not isinstance(cursor, str) or cursor in seen:
                raise SlackError("некорректный курсор страниц")
            seen.add(cursor)
            params["cursor"] = cursor

    async def direct_conversations(self) -> list[dict[str, Any]]:
        """Личные и групповые диалоги пользователя с обработкой всех страниц."""
        return await self.conversations(types="im,mpim")

    async def conversations(self, *, types: str) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"types": types, "exclude_archived": "true", "limit": 200}
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        while True:
            data = await self.call("conversations.list", params)
            channels = data.get("channels")
            if not isinstance(channels, list) or not all(
                isinstance(item, dict) for item in channels
            ):
                raise SlackError("некорректный список диалогов")
            result.extend(channels)
            self._conversations.update(
                {item["id"]: item for item in channels if isinstance(item.get("id"), str)}
            )
            metadata = data.get("response_metadata") or {}
            cursor = metadata.get("next_cursor", "") if isinstance(metadata, dict) else ""
            if not cursor:
                return result
            if not isinstance(cursor, str) or cursor in seen:
                raise SlackError("некорректный курсор диалогов")
            seen.add(cursor)
            params["cursor"] = cursor

    async def search_mentions(self, user_id: str, *, after_date: str) -> list[dict[str, Any]]:
        """Восстановление упоминаний после потери доставки Events API."""
        return await self.search_messages(query=f"<@{user_id}>", after_date=after_date)

    async def search_conversation(
        self, channel: str, *, after_date: str, mention_user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Свежие ответы в старых тредах без чтения всего архива корней."""
        info = self._conversations.get(channel)
        if info is None:
            data = await self.call("conversations.info", {"channel": channel})
            info = data.get("channel")
            if not isinstance(info, dict):
                raise SlackError("некорректный профиль диалога")
            self._conversations[channel] = info
        peer = info.get("user")
        target = (
            f"<@{peer}>"
            if info.get("is_im") and isinstance(peer, str)
            else str(info.get("name") or f"<#{channel}>")
        )
        mention = f" <@{mention_user_id}>" if mention_user_id else ""
        matches = await self.search_messages(query=f"in:{target}{mention}", after_date=after_date)
        # Поиск зависит от пользовательских настроек Slack; чужие диалоги не смешиваем.
        return [
            item
            for item in matches
            if isinstance(item.get("channel"), dict) and item["channel"].get("id") == channel
        ]

    async def search_messages(self, *, query: str, after_date: str) -> list[dict[str, Any]]:
        return await self._search_window(
            query=query,
            after=date.fromisoformat(after_date),
            before=None,
        )

    async def _search_window(
        self, *, query: str, after: date, before: date | None
    ) -> list[dict[str, Any]]:
        # Slack сбрасывает page > 100 на первую страницу. Делим архив по дням.
        window_query = f"{query} after:{after.isoformat()}"
        if before is not None:
            window_query += f" before:{before.isoformat()}"
        page = 1
        result: list[dict[str, Any]] = []
        while True:
            data = await self.call(
                "search.messages",
                {
                    "query": window_query,
                    "count": 100,
                    "page": page,
                    "sort": "timestamp",
                    "sort_dir": "asc",
                },
            )
            matches = data.get("messages")
            if not isinstance(matches, dict) or not isinstance(matches.get("matches"), list):
                raise SlackError("некорректные результаты поиска")
            items = matches["matches"]
            if not all(isinstance(item, dict) for item in items):
                raise SlackError("некорректные результаты поиска")
            paging = matches.get("paging")
            if not isinstance(paging, dict) or not isinstance(paging.get("pages"), int):
                raise SlackError("Slack не вернул число страниц поиска")
            returned_page = paging.get("page", page)
            if returned_page != page:
                raise SlackError("Slack вернул другую страницу поиска", transient=True)
            total = matches.get("total", paging.get("total", 0))
            if paging["pages"] > 100 or (isinstance(total, int) and total > 10000):
                end = before or (datetime.now(UTC).date() + timedelta(days=2))
                if (end - after).days <= 2:
                    raise SlackError(
                        "слишком много результатов поиска за один день", transient=True
                    )
                # Округление вверх сохраняет прогресс правого окна: его after = middle - 1.
                middle = after + timedelta(days=((end - after).days + 1) // 2)
                earlier = await self._search_window(query=query, after=after, before=middle)
                later = await self._search_window(
                    query=query, after=middle - timedelta(days=1), before=before
                )
                unique = {
                    (
                        str(
                            channel.get("id")
                            if isinstance(channel := item.get("channel"), dict)
                            else None
                        ),
                        str(item.get("ts")),
                    ): item
                    for item in [*earlier, *later]
                }
                return list(unique.values())
            result.extend(items)
            if page >= paging["pages"]:
                return result
            page += 1

    async def send(self, *, channel: str, text: str, thread_ts: str | None) -> dict[str, Any]:
        payload: dict[str, Any] = {"channel": channel, "text": text}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        result = await self.call("chat.postMessage", payload, sending=True)
        if not isinstance(result.get("ts"), str) or not isinstance(result.get("channel"), str):
            raise SlackSendUncertain()
        return result

    async def send_files(
        self, *, channel: str, text: str, thread_ts: str | None, files: list[tuple[str, bytes]]
    ) -> dict[str, Any]:
        if self._scopes is not None and "files:write" not in self._scopes:
            raise SlackError("для файлов нужно разрешение files:write; переподключите Slack")
        uploaded: list[dict[str, str]] = []
        for name, content in files:
            prepared = await self.call(
                "files.getUploadURLExternal",
                {"filename": name, "length": len(content)},
                form_post=True,
            )
            url, identifier = prepared.get("upload_url"), prepared.get("file_id")
            if (
                not isinstance(url, str)
                or not _slack_file_url(url)
                or not isinstance(identifier, str)
            ):
                raise SlackError("некорректный адрес загрузки файла")
            try:
                response = await self._client.post(
                    url,
                    content=content,
                    headers={"Content-Type": "application/octet-stream"},
                    follow_redirects=False,
                )
            except httpx.TransportError as exc:
                raise SlackError("не удалось загрузить файл", transient=True) from exc
            if response.status_code != 200:
                raise SlackError(f"не удалось загрузить файл (HTTP {response.status_code})")
            uploaded.append({"id": identifier, "title": name})
        payload: dict[str, Any] = {
            "files": uploaded,
            "channel_id": channel,
            "initial_comment": text,
        }
        if thread_ts:
            payload["thread_ts"] = thread_ts
        result = await self.call("files.completeUploadExternal", payload, sending=True)
        # После публикации отсутствие квитанции означает неизвестный результат,
        # а не разрешение повторить отправку.
        try:
            candidates = result.get("files") or []
            for attempt in range(FILE_RECEIPT_ATTEMPTS):
                for file in candidates:
                    shares = file.get("shares") or {}
                    for group in ("public", "private"):
                        for share in (shares.get(group) or {}).get(channel, []):
                            ts = share.get("ts")
                            if isinstance(ts, str) and ts.replace(".", "", 1).isdigit():
                                return {"ts": ts, "channel": channel, "files": uploaded}
                if attempt + 1 == FILE_RECEIPT_ATTEMPTS:
                    break
                info = await self.call("files.info", {"file": uploaded[0]["id"]})
                candidates = [info.get("file") or {}]
                await asyncio.sleep(FILE_RECEIPT_DELAY_SECONDS * (attempt + 1))
        except (SlackError, TypeError, AttributeError) as exc:
            raise SlackSendUncertain() from exc
        raise SlackSendUncertain()

    async def download(self, url: str, *, max_bytes: int = MAX_FILE_BYTES) -> bytes:
        """Не отправляет токен на внешние хосты и не следует перенаправлениям."""
        if not _slack_file_url(url):
            raise SlackError("внешнее вложение нельзя скачать с токеном Slack")
        try:
            async with self._client.stream(
                "GET",
                url,
                headers={"Authorization": f"Bearer {self._token}"},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise SlackError(f"файл недоступен (HTTP {response.status_code})")
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > max_bytes:
                    raise SlackError("файл превышает допустимый размер")
                result = bytearray()
                async for chunk in response.aiter_bytes():
                    result.extend(chunk)
                    if len(result) > max_bytes:
                        raise SlackError("файл превышает допустимый размер")
                return bytes(result)
        except httpx.TransportError as exc:
            raise SlackError("не удалось скачать файл", transient=True) from exc


@asynccontextmanager
async def open_slack_client(token: str) -> AsyncIterator[SlackClient]:
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        yield SlackClient(token=token, http_client=client)
