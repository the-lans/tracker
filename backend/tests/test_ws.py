"""`/ws/tasks/{task_id}/status` (раздел 18.1 ТЗ).

Проверки авторизации (без токена / с недействительным токеном) не касаются
БД — они безопасно проверяются через `TestClient.websocket_connect`
(отдельный event loop `anyio`-портала), в отличие от `_fetch_state`,
использующего `db.session.async_session_factory` — тестируется напрямую
как обычная async-функция в event loop'е `pytest-asyncio`, чтобы не
столкнуться с привязкой asyncpg-соединений к loop'у (см.
`conftest.py::db_session`); данные для неё коммитятся через тот же
`async_session_factory`, а не через `db_session`-фикстуру, чей rollback
после теста не виден другому соединению.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from starlette.websockets import WebSocketDisconnect

from db.models.enums import TaskStatus, UserRole
from db.models.tasks import Task
from db.models.users import User
from db.session import async_session_factory
from main import app
from services.auth_tokens import SessionClaims, issue_session_token
from services.browser_session import session_cookie_name
from services.output_stream import output_channel_name, publish_output_delta
from ws.tasks import (
    TaskState,
    _access_denied_close_code,
    _fetch_state,
    serve_task_events,
    stream_task_events,
)


class TestCookieHandshake:
    """Cookie из handshake; старое сообщение auth не требуется и не авторизует."""

    @pytest.mark.parametrize(
        "token", [None, "", "not-a-real-token", "%D1%82%D0%BE%D0%BA%D0%B5%D0%BD"]
    )
    def test_rejected(self, token: str | None) -> None:
        headers = {"origin": "https://tracker.botelo.ru"}
        if token is not None:
            headers["cookie"] = f"{session_cookie_name()}={token}"
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            TestClient(app).websocket_connect(
                f"/ws/tasks/{uuid.uuid4()}/status",
                headers=headers,
            ) as websocket,
        ):
            websocket.receive_json()
        assert exc_info.value.code == 4401

    def test_silent_client_closed(self) -> None:
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            TestClient(app).websocket_connect(
                f"/ws/tasks/{uuid.uuid4()}/status", headers={"origin": "https://tracker.botelo.ru"}
            ) as websocket,
        ):
            websocket.receive_json()

        assert exc_info.value.code == 4401

    def test_token_in_url_ignored(self) -> None:
        """Старый способ — токен в адресе — больше не авторизует."""

        token = issue_session_token(uuid.uuid4())
        url = f"/ws/tasks/{uuid.uuid4()}/status?token={token}"
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            TestClient(app).websocket_connect(
                url, headers={"origin": "https://tracker.botelo.ru"}
            ) as websocket,
        ):
            websocket.receive_json()

        assert exc_info.value.code == 4401


async def test_fetch_state_returns_none_for_unknown_task(run_migrations: None) -> None:
    assert await _fetch_state(uuid.uuid4()) is None


async def test_fetch_state_returns_current_status(run_migrations: None) -> None:
    """`_fetch_state` читает через `db.session.async_session_factory`
    (реальный, отдельный от `db_session`-фикстуры пул соединений) — фикстура
    `db_session` оборачивает изменения в транзакцию, которая откатывается
    после теста и потому НИКОГДА не видна из другого соединения (см.
    docstring модуля). Здесь строка коммитится по-настоящему через тот же
    `async_session_factory`, которым пользуется сам `_fetch_state`, и
    удаляется вручную по завершении теста."""
    user_id = uuid.uuid4()
    task_id = uuid.uuid4()
    async with async_session_factory() as session:
        session.add(
            User(id=user_id, email=f"{task_id}@example.com", role=UserRole.ADMIN, is_active=True),
        )
        await session.commit()
        session.add(
            Task(
                id=task_id,
                code=f"RR-{task_id.hex[:8]}",
                title="Задача для WS",
                description="",
                status=TaskStatus.IN_PROGRESS,
                created_by=user_id,
            ),
        )
        await session.commit()

    try:
        assert await _fetch_state(task_id) == TaskState(TaskStatus.IN_PROGRESS)
    finally:
        async with async_session_factory() as session:
            task = await session.get(Task, task_id)
            if task is not None:
                await session.delete(task)
            user = await session.get(User, user_id)
            if user is not None:
                await session.delete(user)
            await session.commit()


class TestStreamTaskEvents:
    async def test_forwards_status_and_output(self, redis_client: Redis) -> None:
        task_id = uuid.uuid4()
        node_log_id = uuid.uuid4()
        account_id = uuid.uuid4()
        states = [
            TaskState(TaskStatus.IN_PROGRESS),
            TaskState(TaskStatus.IN_PROGRESS),
            TaskState(TaskStatus.IN_PROGRESS, current_llm_account_id=account_id),
            TaskState(TaskStatus.PLAN_REVIEW, current_llm_account_id=account_id),
            TaskState(TaskStatus.REFINING, current_llm_account_id=account_id, chat_active=True),
        ]
        sent: list[dict[str, Any]] = []
        received_status = asyncio.Event()

        async def fetch_state(_task_id: uuid.UUID) -> TaskState | None:
            return states.pop(0) if states else None

        async def send(payload: dict[str, Any]) -> None:
            sent.append(payload)
            received_status.set()

        streaming = asyncio.create_task(
            stream_task_events(
                send,
                task_id=task_id,
                redis_client=redis_client,
                fetch_state=fetch_state,
            ),
        )
        await asyncio.wait_for(received_status.wait(), timeout=5)
        await publish_output_delta(
            redis_client,
            task_id=task_id,
            node_log_id=node_log_id,
            text="Привет",
        )
        await asyncio.wait_for(streaming, timeout=10)

        assert sent == [
            {"type": "status", "task_id": str(task_id), "status": "in_progress"},
            {"type": "output_delta", "node_log_id": str(node_log_id), "text": "Привет"},
            {
                "type": "llm_account",
                "task_id": str(task_id),
                "current_llm_account_id": str(account_id),
            },
            {"type": "status", "task_id": str(task_id), "status": "plan_review"},
            {"type": "status", "task_id": str(task_id), "status": "refining"},
            {"type": "chat", "task_id": str(task_id), "chat_active": True},
        ]


class TestServeTaskEvents:
    async def test_disconnect_unsubscribes(self, redis_client: Redis) -> None:
        """
        Задача не меняется, отправлять нечего — закрытие вкладки всё равно
        освобождает подписку Redis.
        """
        task_id = uuid.uuid4()
        closed = asyncio.Event()

        class IdleClient:
            sent: list[dict[str, Any]] = []

            async def send_json(self, payload: dict[str, Any]) -> None:
                self.sent.append(payload)

            async def receive(self) -> dict[str, Any]:
                await closed.wait()
                return {"type": "websocket.disconnect", "code": 1001}

            async def close(self, code: int) -> None:
                raise AssertionError(f"сокет уже закрыт клиентом, close({code}) не нужен")

        async def fetch_state(_task_id: uuid.UUID) -> TaskState | None:
            return TaskState(TaskStatus.DONE)

        serving = asyncio.create_task(
            serve_task_events(
                websocket=IdleClient(),  # type: ignore[arg-type]
                task_id=task_id,
                redis_client=redis_client,
                fetch_state=fetch_state,
            ),
        )
        channel = output_channel_name(task_id)
        for _ in range(50):
            if dict(await redis_client.pubsub_numsub(channel)).get(channel.encode()):
                break
            await asyncio.sleep(0.05)
        assert dict(await redis_client.pubsub_numsub(channel))[channel.encode()] == 1

        closed.set()
        await asyncio.wait_for(serving, timeout=5)

        assert dict(await redis_client.pubsub_numsub(channel))[channel.encode()] == 0


class TestAccessRecheck:
    async def test_lost_access_closes_stream(
        self,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Раздел 19.2: заблокированный посреди потока пользователь отключается."""
        monkeypatch.setattr("ws.tasks.ACCESS_RECHECK_POLLS", 1)
        monkeypatch.setattr("ws.tasks._POLL_INTERVAL_SECONDS", 0.01)
        checks: list[int | None] = [None, 4401]

        async def check_access() -> int | None:
            return checks.pop(0)

        async def fetch_state(_task_id: uuid.UUID) -> TaskState | None:
            return TaskState(TaskStatus.IN_PROGRESS)

        async def send(_payload: dict[str, Any]) -> None:
            return None

        close_code = await asyncio.wait_for(
            stream_task_events(
                send,
                task_id=uuid.uuid4(),
                redis_client=redis_client,
                fetch_state=fetch_state,
                check_access=check_access,
            ),
            timeout=5,
        )

        assert close_code == 4401


class TestAccessDeniedCloseCode:
    """Раздел 19.2: канал задачи — только для активного автора или `admin`."""

    @pytest.mark.parametrize(
        ("viewer_is_owner", "viewer_active", "session_version", "expected"),
        [
            (True, True, 0, None),
            (False, True, 0, 4404),
            (True, False, 0, 4401),
            (True, True, 1, 4401),
        ],
        ids=["owner", "stranger", "blocked", "revoked_sessions"],
    )
    async def test_close_code(
        self,
        run_migrations: None,
        viewer_is_owner: bool,
        viewer_active: bool,
        session_version: int,
        expected: int | None,
    ) -> None:
        owner_id, stranger_id, task_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with async_session_factory() as session:
            session.add_all(
                [
                    User(
                        id=owner_id,
                        email=f"{owner_id}@example.com",
                        role=UserRole.USER,
                        is_active=viewer_active,
                        session_version=session_version,
                    ),
                    User(
                        id=stranger_id,
                        email=f"{stranger_id}@example.com",
                        role=UserRole.USER,
                        is_active=True,
                    ),
                ],
            )
            await session.commit()
            session.add(
                Task(
                    id=task_id,
                    code=f"RR-{task_id.hex[:8]}",
                    title="t",
                    description="",
                    created_by=owner_id,
                ),
            )
            await session.commit()

        viewer_id = owner_id if viewer_is_owner else stranger_id
        try:
            claims = SessionClaims(user_id=viewer_id, session_version=0)
            assert await _access_denied_close_code(claims=claims, task_id=task_id) == expected
        finally:
            async with async_session_factory() as session:
                await session.execute(sa.delete(Task).where(Task.id == task_id))
                await session.execute(sa.delete(User).where(User.id.in_([owner_id, stranger_id])))
                await session.commit()


class TestSessionLifecycle:
    @pytest.mark.parametrize("origin", [None, "null", "https://evil.example"])
    def test_rejects_foreign_origin(self, origin: str | None) -> None:
        headers = {} if origin is None else {"origin": origin}
        with pytest.raises(WebSocketDisconnect) as error:
            with TestClient(app).websocket_connect(
                f"/ws/tasks/{uuid.uuid4()}/status",
                headers=headers,
            ) as websocket:
                websocket.receive_json()
        assert error.value.code == 4403

    async def test_expiry_cleans_busy_stream(self, redis_client: Redis) -> None:
        task_id = uuid.uuid4()
        closed_codes: list[int] = []
        received: list[dict[str, Any]] = []

        class BusyClient:
            async def receive(self) -> dict[str, Any]:
                await asyncio.Event().wait()
                return {}

            async def send_json(self, payload: dict[str, Any]) -> None:
                received.append(payload)

            async def close(self, *, code: int) -> None:
                closed_codes.append(code)

        async def fetch(_task_id: uuid.UUID) -> TaskState:
            return TaskState(TaskStatus.IN_PROGRESS)

        async def publish() -> None:
            while True:
                await publish_output_delta(
                    redis_client, task_id=task_id, node_log_id=uuid.uuid4(), text="busy"
                )
                await asyncio.sleep(0.001)

        publisher = asyncio.create_task(publish())
        try:
            await asyncio.wait_for(
                serve_task_events(
                    websocket=BusyClient(),  # type: ignore[arg-type]
                    task_id=task_id,
                    redis_client=redis_client,
                    fetch_state=fetch,
                    expires_at=datetime.now(UTC) + timedelta(seconds=0.15),
                ),
                timeout=2,
            )
        finally:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
        assert closed_codes == [4401]
        assert len(received) > 1
        assert (
            dict(await redis_client.pubsub_numsub(output_channel_name(task_id)))[
                output_channel_name(task_id).encode()
            ]
            == 0
        )


class TestActivitySocket:
    async def test_output_channel(self, redis_client: Redis) -> None:

        task_id, node_log_id = uuid.uuid4(), uuid.uuid4()
        subscribed = asyncio.Event()
        received = asyncio.Event()
        sent: list[dict[str, Any]] = []

        async def fetch_state(_task_id: uuid.UUID) -> TaskState:
            subscribed.set()
            return TaskState(TaskStatus.IN_PROGRESS)

        async def send(payload: dict[str, Any]) -> None:
            sent.append(payload)
            if payload["type"] == "activity_changed":
                received.set()

        streaming = asyncio.create_task(
            stream_task_events(
                send,
                task_id=task_id,
                redis_client=redis_client,
                fetch_state=fetch_state,
            )
        )
        try:
            await asyncio.wait_for(subscribed.wait(), timeout=5)
            notification = {
                "type": "activity_changed",
                "node_log_id": str(node_log_id),
                "sequence": 12,
            }
            await redis_client.publish(output_channel_name(task_id), json.dumps(notification))
            await asyncio.wait_for(received.wait(), timeout=5)
            assert sent[-1] == notification
        finally:
            streaming.cancel()
            await asyncio.gather(streaming, return_exceptions=True)
