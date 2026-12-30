"""
Сроки админки важнее ссылок; копия и её БД согласованы, источник не меняется.
"""

from __future__ import annotations

import gzip
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from db.models.chat_activity import ChatActivityEvent, ChatActivityJournal
from db.models.chats import Chat, ChatMessage, SlackEvent
from db.models.enums import AppLogLevel, BackupRunStatus, TaskStatus
from db.models.logs import AppLog
from db.models.test_runs import TestRun
from db.models.token_usage import TokenUsageEvent
from db.models.users import User
from services.backup.dump_filter import CopyFilter, retention_rules
from services.backup.retention import Redaction, RetentionPlan, expired, load_retention
from services.backup.runner import run_backup
from services.backup.selection import BackupSelection
from services.backup.verify import run_verify
from services.slack_events import _save_message
from services.system_settings import get_system_settings
from tests.backup_support import CONFIG, backup_environment, decrypt_object, verify_environment
from tests.factories import make_repository, make_task, make_user
from tests.migration_support import run_alembic
from tests.s3_support import FakeS3Client, fake_storage

NOW = datetime(2026, 12, 20, tzinfo=UTC)
OLD = NOW - timedelta(days=100)


@pytest_asyncio.fixture
async def committed_backup_session(
    scratch_database: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncSession, User, AsyncEngine]]:
    run_alembic(scratch_database, "upgrade", "head")
    monkeypatch.setenv("DATABASE_URL", scratch_database)
    engine = create_async_engine(scratch_database)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            user = await make_user(session)
            yield session, user, engine
    finally:
        await engine.dispose()


class TestBackupRetention:
    async def test_retention_overrides_links(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
        tmp_path: Path,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.task_session_retention_days = settings.chat_session_retention_days = 7
        settings.chat_history_retention_days = 15
        current_user.cleanup_repos_after_days = 3
        current_user.artifacts_retention_days = 90
        task = await make_task(
            db_session,
            created_by=current_user.id,
            status=TaskStatus.ARCHIVED,
            archived_at=OLD,
            finished_at=OLD,
            session_id="retained-reference",
        )
        chat = Chat(
            user_id=current_user.id, title="old", updated_at=OLD, session_id="codex-reference"
        )
        active = Chat(
            user_id=current_user.id, title="active", updated_at=OLD, generation_status="running"
        )
        draft = Chat(user_id=current_user.id, title="draft", updated_at=OLD, draft="unique draft")
        db_session.add_all([chat, active, draft])
        await db_session.commit()
        plan = await load_retention(await db_session.connection(), NOW)
        for component in ("claude_sessions", "user_files"):
            assert task.code in plan.paths[component]
        assert task.code not in plan.paths.get("task_repos", [])
        assert f"chats/{chat.id}" in plan.paths["claude_sessions"]
        assert chat.id in plan.row_ids["chats"]
        assert f"chats/{draft.id}" in plan.paths["claude_sessions"]
        assert active.id not in plan.row_ids["chats"] and draft.id not in plan.row_ids["chats"]
        assert f"chats/{active.id}" not in plan.paths["claude_sessions"]
        root = tmp_path / task.code / "codex"
        root.mkdir(parents=True)
        (root / "config.toml").write_text('path=".tmp/plugins/custom"')
        selection = BackupSelection(
            root=tmp_path,
            component="claude_sessions",
            expired_paths=tuple(plan.paths["claude_sessions"]),
        )
        assert selection.excludes_path(task.code)
        assert selection.excludes_path(f"{task.code}/codex/config.toml")
        assert not selection.excludes_path(task.code + "-other")
        await db_session.refresh(task)
        await db_session.refresh(chat)
        assert task.session_id == "retained-reference" and chat.session_id == "codex-reference"

    async def test_zero_retention(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.task_session_retention_days = settings.chat_session_retention_days = 0
        settings.chat_history_retention_days = 0
        current_user.cleanup_repos_after_days = current_user.artifacts_retention_days = 0
        task = await make_task(
            db_session,
            created_by=current_user.id,
            status=TaskStatus.ARCHIVED,
            archived_at=OLD,
            finished_at=OLD,
        )
        chat = Chat(user_id=current_user.id, title="forever", updated_at=OLD)
        db_session.add(chat)
        await db_session.commit()
        plan = await load_retention(await db_session.connection(), NOW)
        for component in ("claude_sessions", "task_repos", "user_files"):
            assert task.code not in plan.paths.get(component, [])
        assert f"chats/{chat.id}" not in plan.paths.get("claude_sessions", [])
        assert chat.id not in plan.row_ids["chats"]

    def test_cutoff_boundaries(self) -> None:
        assert not expired(NOW - timedelta(days=7), 7, NOW)
        assert expired(NOW - timedelta(days=7, seconds=1), 7, NOW)
        assert not expired(OLD, 0, NOW)
        assert not expired(None, 7, NOW)

    def test_copy_filter(self) -> None:
        expired_id, current_id = str(uuid.uuid4()), str(uuid.uuid4())
        filtering = CopyFilter({"chats": {"id": {expired_id}}})
        header = b"COPY public.chats (id, title) FROM stdin;\n"
        assert filtering.line(header) == header
        assert filtering.line(f"{expired_id}\told\\ttext\\nline\n".encode()) == b""
        row = f"{current_id}\t".encode() + b"x" * (2 * 1024**2) + b"\\t\\n\\\\end\n"
        assert filtering.line(row) == row
        assert filtering.line(b"\\.\n") == b"\\.\n"
        assert filtering.skipped == {"chats": 1}
        scrub = CopyFilter(
            {}, {"chat_messages": [Redaction("chat_id", current_id, {"rendered_prompt": None})]}
        )
        scrub.line(b"COPY public.chat_messages (chat_id, content, rendered_prompt) FROM stdin;\n")
        assert (
            scrub.line(f"{current_id}\tfresh\\nanswer\told context\n".encode())
            == f"{current_id}\tfresh\\nanswer\t\\N\n".encode()
        )

    def test_file_age(self, *, tmp_path: Path) -> None:
        root = tmp_path / "chats/id"
        root.mkdir(parents=True)
        for name in ("old.txt", "referenced.txt", "fresh.txt"):
            (root / name).write_text(name)
        for name in ("old.txt", "referenced.txt"):
            os.utime(root / name, (OLD.timestamp(), OLD.timestamp()))
        selection = BackupSelection(
            root=tmp_path,
            component="user_files",
            file_cutoffs={"chats/id": (NOW - timedelta(days=15)).timestamp()},
            protected_paths=("chats/id/referenced.txt",),
        )
        assert selection.excludes_path("chats/id/old.txt")
        assert not selection.excludes_path("chats/id/referenced.txt")
        assert not selection.excludes_path("chats/id/fresh.txt")

    async def test_bundle_restore(
        self,
        *,
        committed_backup_session: tuple[AsyncSession, User, AsyncEngine],
        redis_client: Redis,
        tmp_path: Path,
    ) -> None:
        db_session, current_user, engine = committed_backup_session
        settings = await get_system_settings(db_session)
        settings.task_session_retention_days = settings.chat_session_retention_days = 7
        settings.chat_history_retention_days = 15
        settings.app_logs_retention_days = 30
        settings.chat_hidden_direct_retention_days = 7
        task = await make_task(
            db_session,
            created_by=current_user.id,
            status=TaskStatus.ARCHIVED,
            archived_at=OLD,
            finished_at=OLD,
            session_id="old-session",
        )
        old = Chat(
            user_id=current_user.id,
            title="expired thread",
            updated_at=OLD,
            slack_team_id="team",
            slack_channel_id="channel",
            slack_thread_ts="100.01",
        )
        fresh = Chat(user_id=current_user.id, title="current", updated_at=NOW)
        hidden = Chat(
            user_id=current_user.id,
            title="hidden",
            hidden=True,
            updated_at=NOW,
            slack_team_id="team",
            slack_channel_id="direct",
        )
        db_session.add_all([old, fresh, hidden])
        await db_session.flush()
        hidden_at = NOW - timedelta(days=10)
        db_session.add_all(
            [
                ChatMessage(
                    chat_id=hidden.id,
                    content="EXPIRED_HIDDEN_SECRET",
                    author="slack",
                    slack_ts=str(hidden_at.timestamp()),
                    created_at=hidden_at,
                    received_at=hidden_at,
                ),
                SlackEvent(
                    event_id="late-hidden-event",
                    user_id=current_user.id,
                    team_id="team",
                    status="done",
                    created_at=NOW,
                    payload={
                        "event": {
                            "channel": "direct",
                            "ts": str(hidden_at.timestamp()),
                            "text": "EXPIRED_RAW_EVENT_SECRET",
                        }
                    },
                ),
            ]
        )
        old_message = ChatMessage(chat_id=old.id, content="EXPIRED_CHAT_SECRET", author="llm")
        db_session.add_all(
            [
                old_message,
                ChatMessage(
                    chat_id=fresh.id, content="CURRENT_MESSAGE" + "\n\t\\\r" * 300_000, author="llm"
                ),
                AppLog(
                    level=AppLogLevel.INFO,
                    source="test",
                    message="EXPIRED_LOG_SECRET",
                    created_at=OLD,
                ),
            ]
        )
        generation_id = uuid.uuid4()
        db_session.add(ChatActivityJournal(generation_id=generation_id, chat_id=old.id))
        await db_session.flush()
        db_session.add(
            TokenUsageEvent(
                request_id=uuid.uuid4(),
                chat_message_id=old_message.id,
                model="test",
                provider="anthropic",
                measurement={"text": "EXPIRED_TOKEN_EVENT"},
            )
        )
        db_session.add(
            ChatActivityEvent(
                generation_id=generation_id,
                sequence=1,
                event_key="old",
                payload={"text": "EXPIRED_TOOL_SECRET"},
                payload_bytes=20,
            )
        )
        await db_session.commit()
        client = FakeS3Client()
        storage = fake_storage(client)
        environment = backup_environment(tmp_path / "backup", engine)
        for component, relative in [
            ("claude_sessions", task.code),
            ("claude_sessions", f"chats/{old.id}"),
            ("user_files", f"chats/{old.id}"),
        ]:
            path = environment.sources.root / component / relative
            path.mkdir(parents=True, exist_ok=True)
            (path / "unique-old.txt").write_text("EXPIRED_FILE_SECRET")
        try:
            run = await run_backup(
                db_session=db_session,
                redis_client=redis_client,
                config=CONFIG,
                storage=storage,
                environment=environment,
                started_at=NOW,
            )
            assert run.status is BackupRunStatus.SUCCESS, run.error_message
            blob = next(
                value
                for key, value in client.objects.items()
                if key.endswith((".tar.gpg", ".tar.gz.gpg"))
            )
            bundle = decrypt_object(blob.body, tmp_path / "decrypted")
            dump = gzip.decompress(next(bundle.glob("*.sql.gz")).read_bytes())
            assert b"EXPIRED_CHAT_SECRET" not in dump
            assert b"EXPIRED_LOG_SECRET" not in dump
            assert b"EXPIRED_TOOL_SECRET" not in dump
            assert b"EXPIRED_TOKEN_EVENT" not in dump
            assert b"EXPIRED_HIDDEN_SECRET" not in dump
            assert b"EXPIRED_RAW_EVENT_SECRET" not in dump
            assert "history_cleared_at=greatest" in (bundle / "after-restore.sql").read_text()
            assert b"CURRENT_MESSAGE" in dump
            assert not any(
                task.code in str(path) or str(old.id) in str(path)
                for path in (bundle / "volumes/claude_sessions").rglob("*")
            )
            verified = await run_verify(
                db_session,
                redis_client,
                config=CONFIG,
                storage=storage,
                environment=verify_environment(tmp_path / "verify"),
            )
            assert verified.status is BackupRunStatus.SUCCESS, verified.error_message
            assert await db_session.get(ChatMessage, old_message.id) is not None
            assert (
                environment.sources.root / "claude_sessions" / task.code / "unique-old.txt"
            ).exists()
        finally:
            await engine.dispose()

    async def test_hidden_history(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.chat_hidden_direct_retention_days = 15
        chat = Chat(user_id=current_user.id, title="hidden", hidden=True, updated_at=NOW)
        db_session.add(chat)
        await db_session.flush()
        old = ChatMessage(
            chat_id=chat.id, content="old", author="llm", created_at=OLD, received_at=OLD
        )
        fresh = ChatMessage(
            chat_id=chat.id,
            content="fresh",
            author="llm",
            created_at=NOW,
            received_at=NOW,
            rendered_prompt="old context",
            attachments=[{"path": "keep.txt"}],
        )
        db_session.add_all([old, fresh])
        await db_session.commit()
        plan = await load_retention(await db_session.connection(), NOW)
        assert old.id in plan.row_ids["chat_messages"]
        assert fresh.id not in plan.row_ids["chat_messages"]
        assert chat.id not in plan.row_ids["chats"]
        assert f"chats/{chat.id}" in plan.paths["claude_sessions"]
        assert f"chats/{chat.id}/keep.txt" in plan.protected_paths["user_files"]
        assert any(
            "rendered_prompt" in rule.replacements for rule in plan.redactions["chat_messages"]
        )

    @pytest.mark.parametrize("has_message", [False, True])
    async def test_hidden_event_replay(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
        has_message: bool,
    ) -> None:
        settings = await get_system_settings(db_session)
        settings.chat_history_retention_days = 30
        settings.chat_direct_history_days = 30
        settings.chat_hidden_direct_retention_days = 7
        now = datetime.now(UTC)
        old = now - timedelta(days=10)
        chat = Chat(
            user_id=current_user.id,
            title="hidden",
            hidden=True,
            updated_at=now,
            slack_team_id="team",
            slack_channel_id="direct",
        )
        db_session.add(chat)
        await db_session.flush()
        if has_message:
            db_session.add(
                ChatMessage(
                    chat_id=chat.id,
                    content="old text",
                    author="slack",
                    slack_ts=str(old.timestamp()),
                    created_at=old,
                    received_at=old,
                )
            )
        events = []
        for event_id, status, channel, at in [
            ("done", "done", "direct", old),
            ("failed", "failed", "direct", old),
            ("queued", "queued", "direct", old),
            ("processing", "processing", "direct", old),
            ("fresh", "done", "direct", now),
            ("other-channel", "done", "other", old),
        ]:
            event = SlackEvent(
                event_id=event_id,
                user_id=current_user.id,
                team_id="team",
                status=status,
                created_at=now,
                error="diagnostic text",
                payload={
                    "event": {
                        "channel": channel,
                        "ts": str(at.timestamp()),
                        "user": "U1",
                        "text": "old text",
                    }
                },
            )
            events.append(event)
        db_session.add_all(events)
        await db_session.commit()
        plan = await load_retention(await db_session.connection(), now)
        filtering = CopyFilter(
            await retention_rules(await db_session.connection(), plan), plan.redactions
        )
        filtering.line(
            b"COPY public.slack_events "
            b"(event_id, payload, status, error, next_retry_at) FROM stdin;\n"
        )
        for event in events:
            row = (
                f"{event.event_id}\t{json.dumps(event.payload)}\t{event.status}"
                "\tdiagnostic text\t\\N\n"
            ).encode()
            filtered = filtering.line(row)
            if event.event_id in ("done", "failed"):
                assert filtered == f"{event.event_id}\t{{}}\tdone\t\\N\t\\N\n".encode()
            else:
                assert filtered == row
            await db_session.refresh(event)
            item = event.payload["event"]
            assert isinstance(item, dict)
            assert item["text"] == "old text"  # Источник не меняется.
        await db_session.execute(sa.delete(ChatMessage).where(ChatMessage.chat_id == chat.id))
        for statement in plan.statements:
            await db_session.execute(sa.text(statement))
        await db_session.commit()
        await db_session.refresh(chat)
        assert chat.history_cleared_at == now - timedelta(days=7)
        item = events[0].payload["event"]
        assert isinstance(item, dict)
        assert not await _save_message(db=db_session, client=AsyncMock(), chat=chat, item=item)

    async def test_large_cascade(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        chat = Chat(user_id=current_user.id, title="large history")
        db_session.add(chat)
        await db_session.flush()
        ids = {uuid.uuid4() for _ in range(33000)}
        await db_session.execute(
            sa.insert(cast(sa.Table, ChatMessage.__table__)),
            [
                {"id": identifier, "chat_id": chat.id, "content": "old", "author": "review"}
                for identifier in ids
            ],
        )
        plan = RetentionPlan(
            now=datetime.now(UTC), settings={}, row_ids={"chats": {chat.id}, "app_logs": ids}
        )
        rules = await retention_rules(await db_session.connection(), plan)
        assert rules["app_logs"]["id"] == {str(value) for value in ids}
        assert rules["chat_messages"]["chat_id"] == {str(chat.id)}
        assert rules["token_usage_events"]["chat_message_id"] == {str(value) for value in ids}

    async def test_active_cleanup(
        self,
        *,
        db_session: AsyncSession,
        current_user: User,
    ) -> None:
        current_user.cleanup_repos_after_days = 3
        task = await make_task(
            db_session, created_by=current_user.id, status=TaskStatus.DONE, finished_at=OLD
        )
        repository = await make_repository(db_session)
        run = TestRun(
            task_id=task.id,
            repository_id=repository.id,
            idempotency_key=uuid.uuid4(),
            check="unit",
            source="test",
            profile={},
            repository_name="repo",
            status="success",
            cleanup_status="running",
        )
        db_session.add(run)
        await db_session.commit()
        plan = await load_retention(await db_session.connection(), NOW)
        assert task.code not in plan.paths.get("task_repos", [])
        run.cleanup_status = "done"
        await db_session.commit()
        plan = await load_retention(await db_session.connection(), NOW)
        assert task.code not in plan.paths.get("task_repos", [])


async def test_expired_test_logs_are_filtered_without_changing_source(
    committed_backup_session: tuple[AsyncSession, User, AsyncEngine],
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    from db.models.repositories import Repository

    session, author, engine = committed_backup_session
    task = await make_task(session, created_by=author.id, status=TaskStatus.DONE, finished_at=OLD)
    repo = Repository(name="retention-logs", git_url="https://git.example.com/repo.git")
    session.add(repo)
    await session.flush()
    run = TestRun(
        task_id=task.id,
        repository_id=repo.id,
        idempotency_key=uuid.uuid4(),
        check="unit",
        source="manual",
        profile={},
        repository_name=repo.name,
        status="passed",
        cleanup_status="done",
        finished_at=OLD,
        logs="EXPIRED_TEST_LOG_SECRET",
        log_artifact="test-logs/old.log",
        attempts=[
            {"status": "failed", "error": "C:\\path\nline\tindent", "log_artifact": "old.log"}
        ],
    )
    session.add(run)
    await session.commit()
    environment = backup_environment(tmp_path, engine)
    files = environment.sources.root / "user_files"
    logs = files / task.code / "test-logs"
    logs.mkdir(parents=True)
    for number in ("", "-attempt-2"):
        (logs / f"{run.id}{number}.log").write_text("EXPIRED_TEST_LOG_FILE")
    (files / task.code / "keep.txt").write_text("USER_FILE_CONTENT")
    local = environment.sources.root / "task_repos" / task.code / "repo/local.py"
    local.parent.mkdir(parents=True)
    local.write_text("UNPUBLISHED_DATA")
    client = FakeS3Client()
    storage = fake_storage(client)
    backup = await run_backup(
        db_session=session,
        redis_client=redis_client,
        config=CONFIG,
        storage=storage,
        environment=environment,
        started_at=NOW,
    )
    assert backup.status is BackupRunStatus.SUCCESS
    assert backup.object_key is not None
    blob = client.objects[backup.object_key]
    bundle = decrypt_object(blob.body, tmp_path / "decrypted")
    sql = gzip.decompress(next(bundle.glob("*.sql.gz")).read_bytes())
    assert b"EXPIRED_TEST_LOG_SECRET" not in sql
    assert not list((bundle / "volumes/user_files" / task.code / "test-logs").glob("*.log"))
    assert (
        bundle / "volumes/user_files" / task.code / "keep.txt"
    ).read_text() == "USER_FILE_CONTENT"
    assert (
        bundle / "volumes/task_repos" / task.code / "repo/local.py"
    ).read_text() == "UNPUBLISHED_DATA"
    assert local.read_text() == "UNPUBLISHED_DATA" and len(list(logs.glob("*.log"))) == 2
    await session.refresh(run)
    assert run.logs == "EXPIRED_TEST_LOG_SECRET" and run.logs_cleaned_at is None
    assert run.attempts[0]["log_artifact"] == "old.log"
    verified = await run_verify(
        session,
        redis_client,
        config=CONFIG,
        storage=storage,
        environment=verify_environment(tmp_path),
    )
    assert verified.status is BackupRunStatus.SUCCESS
