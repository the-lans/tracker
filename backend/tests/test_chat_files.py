"""
Файлы изолированы по чату, агент готовит черновик, отправляет только пользователь.
"""

from __future__ import annotations

import asyncio
import io
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from claude_agent_sdk import PermissionResultAllow
from claude_agent_sdk.types import ToolPermissionContext
from fastapi import UploadFile
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from clients.host_tools import definitions
from clients.slack import SlackIdentity, SlackSendUncertain
from db.models.chats import Chat, ChatMessage, SlackConnection
from db.models.users import User
from services import chat_files
from services.chat_agent_files import build_chat_file_tools
from services.chat_files import select_attachments, upload_file
from services.chat_generation import output_permission
from services.chat_prompts import render_chat_prompt
from services.chats import send_draft as send_internal_draft
from services.errors import ConflictError, ValidationError
from services.slack_delivery import send_slack_draft
from tests.factories import make_user
from tests.migration_support import run_alembic
from tests.test_plan_mode import _non_closing_session_factory


@pytest.fixture
async def file_chat(
    db_session: AsyncSession, current_user: User, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Chat:
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    chat = Chat(user_id=current_user.id, title="files")
    db_session.add(chat)
    await db_session.commit()
    root = tmp_path / "chats" / str(chat.id) / "output"
    root.mkdir(parents=True)
    (root / "report.txt").write_text("report")
    return chat


@pytest.fixture
async def committed_file_chat(
    scratch_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], Chat, User]]:
    run_alembic(scratch_database, "upgrade", "head")
    engine = create_async_engine(scratch_database)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    try:
        async with factory() as db:
            user = await make_user(db)
            chat = Chat(
                user_id=user.id,
                title="files",
                draft="Ответ",
                draft_attachments=["output/report.txt"],
            )
            db.add(chat)
            await db.commit()
        output = tmp_path / "chats" / str(chat.id) / "output"
        output.mkdir(parents=True)
        (output / "report.txt").write_text("report")
        yield factory, chat, user
    finally:
        await engine.dispose()


class TestChatFiles:
    @pytest.mark.parametrize(
        "path,method,content_type",
        [
            ("/chats/{chat_id}/files", "post", "multipart/form-data"),
            ("/chats/{chat_id}/attachments", "post", "application/json"),
        ],
    )
    async def test_openapi_contract(
        self,
        *,
        api_client: AsyncClient,
        path: str,
        method: str,
        content_type: str,
    ) -> None:
        response = await api_client.get("/openapi.json")
        assert response.status_code == 200
        schema = response.json()
        operation = schema["paths"][path][method]
        assert content_type in operation["requestBody"]["content"]
        assert "200" in operation["responses"] or "201" in operation["responses"]
        properties = schema["components"]["schemas"]["AttachFilesRequest"]["properties"]
        assert properties["paths"]["maxItems"] == 10
        assert properties["target"]["enum"] == ["prompt", "draft"]

    async def test_prompt_upload(
        self,
        *,
        authed_client: AsyncClient,
        file_chat: Chat,
        db_session: AsyncSession,
    ) -> None:
        paths = []
        for _ in range(2):
            response = await authed_client.post(
                f"/chats/{file_chat.id}/files?attach_to_prompt=true",
                files={"file": ("report.txt", b"local input", "text/plain")},
            )
            assert response.status_code == 201, response.text
            paths.append(response.json()["path"])
        assert paths[0] != paths[1]
        await db_session.refresh(file_chat)
        assert file_chat.prompt_attachments == paths and file_chat.draft_attachments == []
        preview = await render_chat_prompt(db_session, chat=file_chat, text="Read")
        assert all(path in preview.text for path in paths)
        outputs = await authed_client.get(f"/chats/{file_chat.id}/outputs")
        assert len(outputs.json()) == 3

    async def test_scope_upload(
        self, *, authed_client: AsyncClient, file_chat: Chat, db_session: AsyncSession
    ) -> None:
        response = await authed_client.post(
            f"/chats/{file_chat.id}/files",
            files={"file": ("input.pdf", b"document", "application/pdf")},
        )
        assert response.status_code == 201
        uploaded = response.json()
        assert uploaded["path"].startswith("output/uploads/")
        downloaded = await authed_client.get(
            f"/chats/{file_chat.id}/files", params={"path": uploaded["path"]}
        )
        assert downloaded.status_code == 200 and downloaded.content == b"document"
        outputs = await authed_client.get(f"/chats/{file_chat.id}/outputs")
        assert uploaded in outputs.json()
        await db_session.refresh(file_chat)
        assert file_chat.prompt_attachments == file_chat.draft_attachments == []
        assert file_chat.delivery_status is None

    async def test_attachment_validation(
        self,
        *,
        authed_client: AsyncClient,
        file_chat: Chat,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        body = {"target": "draft", "paths": ["output/report.txt"]}
        response = await authed_client.post(f"/chats/{file_chat.id}/attachments", json=body)
        assert response.status_code == 200 and response.json()["draft_attachments"] == body["paths"]
        other = await make_user(db_session)
        private = Chat(user_id=other.id, title="private")
        db_session.add(private)
        await db_session.commit()
        assert (
            await authed_client.post(f"/chats/{private.id}/attachments", json=body)
        ).status_code == 404
        for path in ("../secret", "output/../../secret", "/etc/passwd", "slack/file.txt"):
            bad = await authed_client.post(
                f"/chats/{file_chat.id}/attachments", json={**body, "paths": [path]}
            )
            assert bad.status_code == 422, bad.text
        (tmp_path / "chats" / str(file_chat.id) / "output/link").symlink_to(tmp_path)
        bad = await authed_client.post(
            f"/chats/{file_chat.id}/attachments", json={**body, "paths": ["output/link/secret"]}
        )
        assert bad.status_code in (404, 422)
        file_chat.delivery_status = "unknown"
        await db_session.commit()
        assert (
            await authed_client.post(f"/chats/{file_chat.id}/attachments", json=body)
        ).status_code == 409

    async def test_agent_attachment_scope(
        self,
        *,
        file_chat: Chat,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        identifier = uuid.uuid4()
        file_chat.generation_id, file_chat.generation_status = identifier, "running"
        await db_session.commit()
        monkeypatch.setattr(
            "services.chat_agent_files.async_session_factory",
            _non_closing_session_factory(db_session),
        )
        tools = definitions(
            build_chat_file_tools(
                user_id=current_user.id, chat_id=file_chat.id, generation_id=identifier
            )
        )
        assert [tool.name for tool in tools] == ["attach"]
        result = await tools[0].handler({"paths": ["output/report.txt"]})
        assert not result.get("is_error")
        await db_session.refresh(file_chat)
        assert (
            file_chat.draft_attachments == ["output/report.txt"]
            and file_chat.delivery_status is None
        )
        file_chat.generation_status = "idle"
        await db_session.commit()
        assert (await tools[0].handler({"paths": ["output/report.txt"]})).get("is_error")

    async def test_upload_limit(
        self,
        *,
        authed_client: AsyncClient,
        file_chat: Chat,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("services.chat_files.MAX_UPLOAD_BYTES", 4)
        response = await authed_client.post(
            f"/chats/{file_chat.id}/files", files={"file": ("big.txt", b"12345", "text/plain")}
        )
        assert response.status_code == 422
        assert not list(tmp_path.rglob("*.part"))
        assert not list(tmp_path.rglob("big.txt"))

    async def test_unread_count(
        self,
        *,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        now = datetime.now(UTC)
        other = await make_user(db_session)
        db_session.add_all(
            [
                Chat(user_id=current_user.id, title="visible", unread_at=now),
                Chat(user_id=current_user.id, title="hidden", hidden=True, unread_at=now),
                Chat(
                    user_id=current_user.id,
                    title="read",
                    unread_at=now - timedelta(seconds=1),
                    read_at=now,
                ),
                Chat(user_id=other.id, title="private", unread_at=now),
            ]
        )
        await db_session.commit()
        response = await authed_client.get("/chats/unread-count")
        assert response.status_code == 200 and response.json() == {"count": 1}

    @pytest.mark.parametrize(
        "team,channel,hidden,expected",
        [
            ("T1", "C1", False, 0),
            ("T1", "C2", False, 1),
            ("T2", "C1", False, 1),
            (None, None, False, 1),
            (None, None, True, 0),
        ],
    )
    async def test_unread_visibility(
        self,
        *,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        team: str | None,
        channel: str | None,
        hidden: bool,
        expected: int,
    ) -> None:
        db_session.add(
            SlackConnection(
                user_id=current_user.id,
                team_id="T1",
                slack_user_id="U1",
                excluded_channel_ids=["C1"],
            )
        )
        db_session.add(
            Chat(
                user_id=current_user.id,
                title="Непрочитанный",
                unread_at=datetime.now(UTC),
                slack_team_id=team,
                slack_channel_id=channel,
                hidden=hidden,
            )
        )
        await db_session.commit()
        count = await authed_client.get("/chats/unread-count")
        listed = await authed_client.get("/chats")
        assert count.status_code == listed.status_code == 200
        assert count.json() == {"count": expected}
        assert sum(chat["unread"] for chat in listed.json()) == expected

    @pytest.mark.parametrize("uncertain", [False, True])
    async def test_slack_attachment_delivery(
        self,
        *,
        file_chat: Chat,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
        uncertain: bool,
        tmp_path: Path,
    ) -> None:
        file_chat.slack_team_id, file_chat.slack_channel_id, file_chat.slack_thread_ts = (
            "T1",
            "C1",
            "100.1",
        )
        file_chat.draft_attachments = ["output/report.txt"]
        db_session.add(SlackConnection(user_id=current_user.id, team_id="T1", slack_user_id="U1"))
        await db_session.commit()
        monkeypatch.setenv("SLACK_USER_TOKEN", "test-token")
        calls: list[dict[str, Any]] = []

        class Client:
            async def identity(self) -> SlackIdentity:
                return SlackIdentity(team_id="T1", user_id="U1")

            async def send_files(self, **args: Any) -> dict[str, Any]:
                calls.append(args)
                if uncertain:
                    raise SlackSendUncertain()
                return {"ts": "101.1", "files": [{"id": "F1"}]}

        @asynccontextmanager
        async def client(_token: str) -> AsyncIterator[Client]:
            yield Client()

        monkeypatch.setattr("services.slack_delivery.open_slack_client", client)
        if uncertain:
            for _ in range(2):
                with pytest.raises(ConflictError):
                    await send_slack_draft(db_session, user=current_user, chat_id=file_chat.id)
            await db_session.refresh(file_chat)
            assert (
                file_chat.draft_attachments == ["output/report.txt"]
                and file_chat.delivery_status == "unknown"
            )
        else:
            message = await send_slack_draft(db_session, user=current_user, chat_id=file_chat.id)
            attachment = message.attachments[0]
            assert attachment["path"].startswith(f"sent/{message.id}/")
            source = tmp_path / "chats" / str(file_chat.id)
            (source / "output/report.txt").write_text("later report")
            assert (source / attachment["path"]).read_bytes() == b"report"
            await db_session.refresh(file_chat)
            assert file_chat.draft_attachments == []
        assert len(calls) == 1 and calls[0]["thread_ts"] == "100.1"
        assert calls[0]["files"] == [("report.txt", b"report")]

    async def test_internal_attachment(
        self,
        *,
        authed_client: AsyncClient,
        file_chat: Chat,
        current_user: User,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        await select_attachments(
            db=db_session,
            user_id=current_user.id,
            chat_id=file_chat.id,
            target="draft",
            paths=["output/report.txt"],
        )
        response = await authed_client.post(f"/chats/{file_chat.id}/send")
        assert response.status_code == 200, response.text
        path = response.json()["attachments"][0]["path"]
        assert path.startswith(f"sent/{response.json()['id']}/")
        source = tmp_path / "chats" / str(file_chat.id) / "output/report.txt"
        source.write_text("later report")
        source.unlink()
        downloaded = await authed_client.get(f"/chats/{file_chat.id}/files", params={"path": path})
        assert downloaded.status_code == 200 and downloaded.content == b"report"

    @pytest.mark.parametrize("failure", ["refresh", "commit_response"])
    async def test_upload_commit_failure(
        self,
        *,
        db_session: AsyncSession,
        file_chat: Chat,
        current_user: User,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: str,
    ) -> None:
        original_commit = db_session.commit
        original_refresh = db_session.refresh
        commits = 0

        async def commit() -> None:
            nonlocal commits
            await original_commit()
            commits += 1
            if failure == "commit_response" and commits == 2:
                raise sa.exc.SQLAlchemyError("Ответ commit потерян")

        async def refresh(*args: Any, **kwargs: Any) -> None:
            raise sa.exc.SQLAlchemyError("Ошибка refresh после commit")

        monkeypatch.setattr(db_session, "commit", commit)
        if failure == "refresh":
            monkeypatch.setattr(db_session, "refresh", refresh)
        with pytest.raises(sa.exc.SQLAlchemyError):
            await upload_file(
                db_session,
                user_id=current_user.id,
                chat_id=file_chat.id,
                upload=UploadFile(io.BytesIO(b"original"), filename="original.txt"),
                attach_to_prompt=True,
            )
        await original_refresh(file_chat)
        assert len(file_chat.prompt_attachments) == 1
        path = tmp_path / "chats" / str(file_chat.id) / file_chat.prompt_attachments[0]
        assert path.read_bytes() == b"original"
        assert not list(path.parent.glob("*.part"))

    async def test_unicode_filename(
        self,
        *,
        authed_client: AsyncClient,
        file_chat: Chat,
    ) -> None:
        response = await authed_client.post(
            f"/chats/{file_chat.id}/files",
            files={"file": ("я" * 140 + ".txt", b"unicode file", "text/plain")},
        )
        assert response.status_code == 201, response.text
        name = response.json()["name"]
        assert name.endswith(".txt") and len(name.encode("utf-8")) <= 180
        downloaded = await authed_client.get(
            f"/chats/{file_chat.id}/files", params={"path": response.json()["path"]}
        )
        assert downloaded.status_code == 200 and downloaded.content == b"unicode file"

    @pytest.mark.parametrize(
        "name,allowed",
        [
            ("mcp__slack__search", True),
            ("mcp__slack__conversations_replies", True),
            ("mcp__slack__post_message", False),
            ("mcp__slack__files_upload", False),
            ("mcp__tracker-chat__attach", True),
        ],
    )
    async def test_agent_slack_permissions(
        self, *, tmp_path: Path, name: str, allowed: bool
    ) -> None:

        result = await output_permission(tmp_path / "output", tmp_path)(
            name, {}, ToolPermissionContext()
        )
        assert isinstance(result, PermissionResultAllow) is allowed

    async def test_attachment_migration(self, *, scratch_database: str) -> None:

        run_alembic(scratch_database, "upgrade", "a25200000001")
        engine = create_async_engine(scratch_database)
        identifier, owner = uuid.uuid4(), uuid.uuid4()
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.insert(User).values(id=owner, email="migration@example.com")
                )
                await connection.execute(
                    sa.text("INSERT INTO chats(id,user_id,title) VALUES (:id,:owner,'old chat')"),
                    {"id": identifier, "owner": owner},
                )
            run_alembic(scratch_database, "upgrade", "a25300000001")
            async with engine.connect() as connection:
                row = (
                    await connection.execute(
                        sa.text(
                            "SELECT prompt_attachments,draft_attachments,delivery_attachments "
                            "FROM chats WHERE id=:id"
                        ),
                        {"id": identifier},
                    )
                ).one()
                assert row == ([], [], [])
            run_alembic(scratch_database, "downgrade", "a25200000001")
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        sa.text("SELECT title FROM chats WHERE id=:id"), {"id": identifier}
                    )
                    == "old chat"
                )
            run_alembic(scratch_database, "upgrade", "a25300000001")
        finally:
            await engine.dispose()

    async def test_attachment_size(
        self,
        *,
        file_chat: Chat,
        db_session: AsyncSession,
        current_user: User,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        monkeypatch.setattr("services.chat_files.MAX_UPLOAD_BYTES", 8)
        (tmp_path / "chats" / str(file_chat.id) / "output/second.txt").write_bytes(b"abc")
        with pytest.raises(ValidationError):
            await select_attachments(
                db=db_session,
                user_id=current_user.id,
                chat_id=file_chat.id,
                target="draft",
                paths=["output/report.txt", "output/second.txt"],
            )
        await db_session.refresh(file_chat)
        assert file_chat.draft_attachments == []


class TestAttachmentIO:
    @pytest.mark.parametrize("stage", ["freeze", "snapshot"])
    @pytest.mark.parametrize("failure", [False, True])
    async def test_cancel_keeps_lock(
        self,
        *,
        committed_file_chat: tuple[async_sessionmaker[AsyncSession], Chat, User],
        monkeypatch: pytest.MonkeyPatch,
        stage: str,
        failure: bool,
    ) -> None:
        factory, chat, user = committed_file_chat
        ready = threading.Event()
        release = threading.Event()
        request_context = ContextVar("file_request", default="missing")
        token = request_context.set("current request")
        observed: dict[str, Any] = {}
        operation = getattr(chat_files, f"_{stage}_attachments")

        def blocked(*args: Any, **kwargs: Any) -> Any:
            observed["thread"] = threading.get_ident()
            observed["context"] = request_context.get()
            ready.set()
            if not release.wait(10):
                raise TimeoutError("Тест не освободил файловый поток")
            if failure:
                raise OSError("Ошибка I/O после отмены")
            return operation(*args, **kwargs)

        monkeypatch.setattr(chat_files, f"_{stage}_attachments", blocked)

        async def send() -> None:
            async with factory() as db:
                await send_internal_draft(db, user=user, chat=chat)

        sending = asyncio.create_task(send())
        statement = sa.select(Chat.id).where(Chat.id == chat.id).with_for_update(nowait=True)
        try:
            assert await asyncio.to_thread(ready.wait, 2)
            assert observed["thread"] != threading.get_ident()
            assert observed["context"] == "current request"
            sending.cancel()
            await asyncio.sleep(0)
            sending.cancel()
            await asyncio.sleep(0)
            assert not sending.done()
            async with factory() as observer:
                with pytest.raises(sa.exc.DBAPIError) as error:
                    await observer.execute(statement)
                assert getattr(error.value.orig, "sqlstate", None) == "55P03"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await sending
            async with factory() as observer:
                assert await observer.scalar(statement) == chat.id
                saved = await observer.get(Chat, chat.id)
                assert saved is not None and saved.draft == "Ответ"
                assert saved.draft_attachments == ["output/report.txt"]
                assert (
                    await observer.scalar(
                        sa.select(sa.func.count())
                        .select_from(ChatMessage)
                        .where(ChatMessage.chat_id == chat.id)
                    )
                    == 0
                )
        finally:
            release.set()
            if not sending.done():
                sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
            request_context.reset(token)
