"""
Изоляция очистки сессий и восстановление очереди после Redis-сбоя.
"""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient, ConnectError
from redis.asyncio import Redis
from redis.exceptions import ResponseError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat, ChatMessage
from db.models.enums import ManualRequestStatus, TaskStatus
from db.models.prompts import TaskManualRequestQueue
from db.models.settings import SystemSettings
from services import chat_retention, disk_cleanup, session_file_cleanup, test_build_cache
from services.disk_monitor import FilesystemSample
from services.manual_queue import clear_recovered_manual_queue_lock
from services.session_heartbeat import keep_session_heartbeat
from services.system_settings import get_system_settings
from services.task_retention import SessionHistoryPass
from tests.disk_support import age, sample
from tests.factories import make_task, make_user


class TestSessionCleanup:
    @pytest.mark.parametrize("progress_unavailable", [False, True])
    async def test_expired_session(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        progress_unavailable: bool,
    ) -> None:
        user = await make_user(db_session)
        old = datetime.now(UTC) - timedelta(days=181)
        chat = Chat(user_id=user.id, title="Old", updated_at=old, session_id="old-session")
        db_session.add(chat)
        await db_session.flush()
        message = ChatMessage(chat_id=chat.id, author="User", content="Keep this message")
        db_session.add(message)
        await db_session.commit()
        path = tmp_path / "chats" / str(chat.id)
        path.mkdir(parents=True)
        (path / "history").write_text("history")
        age(path)
        # Для этого сценария проверяем 3-дневный технический срок отдельно от истории 180 дней.
        settings = await get_system_settings(db_session)
        settings.chat_session_retention_days = 3
        settings.session_temp_retention_hours = 8760
        chat.updated_at = datetime.now(UTC) - timedelta(days=4)
        await db_session.commit()
        monkeypatch.setattr(session_file_cleanup, "resolve_sessions_root", lambda: tmp_path)
        if progress_unavailable:
            monkeypatch.setattr(
                session_file_cleanup, "write_json", Mock(side_effect=OSError(28, "No space left"))
            )
        report = await session_file_cleanup.cleanup_session_files(
            db_session, redis_client, settings=settings
        )
        assert report["removed_bytes"] == 7
        assert not path.exists()
        await db_session.refresh(chat)
        assert chat.session_id is None
        assert chat.updated_at < datetime.now(UTC) - timedelta(days=3)
        assert await db_session.get(ChatMessage, message.id) is not None

    @pytest.mark.parametrize("protected", ["draft", "prompt", "generating", "delivery"])
    async def test_active_chat_files_are_protected(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        protected: str,
    ) -> None:
        user = await make_user(db_session)
        chat = Chat(
            user_id=user.id,
            title="Protected",
            updated_at=datetime.now(UTC) - timedelta(days=200),
            draft="draft" if protected == "draft" else "",
            reply_prompt="prompt" if protected == "prompt" else "",
            generation_status="running" if protected == "generating" else "idle",
            delivery_status="sending" if protected == "delivery" else None,
        )
        db_session.add(chat)
        await db_session.commit()
        path = tmp_path / "chats" / str(chat.id)
        path.mkdir(parents=True)
        (path / "history").write_text("keep")
        age(path)
        monkeypatch.setattr(session_file_cleanup, "resolve_sessions_root", lambda: tmp_path)
        settings = await get_system_settings(db_session)
        await session_file_cleanup.cleanup_session_files(
            db_session, redis_client, settings=settings
        )
        assert (path / "history").read_text() == "keep"

    async def test_live_lease(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        user = await make_user(db_session)
        task = await make_task(
            db_session,
            created_by=user.id,
            status=TaskStatus.DONE,
            updated_at=datetime.now(UTC) - timedelta(days=4),
        )
        await db_session.commit()
        cache = tmp_path / task.code / "codex" / ".tmp" / ".staging"
        cache.mkdir(parents=True)
        (cache / "file").write_text("keep")
        age(cache)
        monkeypatch.setattr(session_file_cleanup, "resolve_sessions_root", lambda: tmp_path)
        settings = await get_system_settings(db_session)
        async with keep_session_heartbeat(redis_client, task.id):
            result = await session_file_cleanup.cleanup_session_files(
                db_session, redis_client, settings=settings
            )
        assert result["busy"] == 1
        assert (cache / "file").exists()

    async def test_unlimited_retention(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        user = await make_user(db_session)
        old = datetime.now(UTC) - timedelta(days=400)
        chat = Chat(user_id=user.id, title="Forever", updated_at=old, session_id="keep")
        db_session.add(chat)
        await db_session.commit()
        path = tmp_path / "chats" / str(chat.id)
        path.mkdir(parents=True)
        (path / "history").write_text("keep")
        age(path)
        settings = await get_system_settings(db_session)
        settings.task_session_retention_days = 0
        settings.chat_session_retention_days = 0
        settings.chat_history_retention_days = 0
        await db_session.commit()
        monkeypatch.setattr(session_file_cleanup, "resolve_sessions_root", lambda: tmp_path)
        monkeypatch.setattr(chat_retention, "resolve_sessions_root", lambda: tmp_path)
        monkeypatch.setattr(chat_retention, "chat_artifact_dir", lambda _: tmp_path / "artifacts")
        await session_file_cleanup.cleanup_session_files(
            db_session, redis_client, settings=settings
        )
        await chat_retention.purge_old_chats(db_session, now=datetime.now(UTC))
        assert (path / "history").exists()
        await db_session.refresh(chat)
        assert chat.session_id == "keep"
        assert (
            await SessionHistoryPass(db_session, now=datetime.now(UTC), root=tmp_path).candidates()
            == []
        )

    async def test_progress_and_budgets(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        user = await make_user(db_session)
        old = datetime.now(UTC) - timedelta(days=200)
        tasks = [
            await make_task(db_session, created_by=user.id, status=TaskStatus.DONE)
            for _ in range(3)
        ]
        for task in tasks:
            task.updated_at = old
            (tmp_path / task.code).mkdir()
        chat = Chat(user_id=user.id, title="Old", updated_at=old, session_id="expired")
        db_session.add(chat)
        await db_session.commit()
        path = tmp_path / "chats" / str(chat.id)
        path.mkdir(parents=True)
        (path / "history").write_text("old")
        age(path)
        settings = await get_system_settings(db_session)
        settings.chat_session_retention_days = 3
        await db_session.commit()
        clock = [0]
        visited = []

        async def clean(path: Path, *args: object) -> int:
            visited.append(path.name)
            clock[0] += 61
            return 0

        monkeypatch.setattr(session_file_cleanup, "resolve_sessions_root", lambda: tmp_path)
        monkeypatch.setattr(
            session_file_cleanup, "time", SimpleNamespace(monotonic=lambda: clock[0])
        )
        monkeypatch.setattr(session_file_cleanup, "stop_task_session_containers", AsyncMock())
        monkeypatch.setattr(session_file_cleanup, "_clean", clean)
        queries = AsyncMock(wraps=db_session.scalars)
        monkeypatch.setattr(db_session, "scalars", queries)
        for _ in range(3):
            await session_file_cleanup.cleanup_session_files(
                db_session, redis_client, settings=settings
            )
        assert len(visited) == 3 and set(visited) == {task.code for task in tasks}
        assert not path.exists()
        await db_session.refresh(chat)
        assert chat.session_id is None
        assert all(call.args[0]._limit_clause.value == 100 for call in queries.call_args_list)
        # Конец диапазона сбрасывает курсор; следующий проход повторяет полный обход.
        for _ in range(2):
            await session_file_cleanup.cleanup_session_files(
                db_session, redis_client, settings=settings
            )
        assert visited[-1] == visited[0] and len(visited) == 4


class TestCleanupRecovery:
    @pytest.mark.parametrize("status", [ManualRequestStatus.QUEUED, ManualRequestStatus.PROCESSING])
    async def test_recovery_releases_only_orphan_lock(
        self, db_session: AsyncSession, redis_client: Redis, status: ManualRequestStatus
    ) -> None:
        user = await make_user(db_session)
        task = await make_task(db_session, created_by=user.id, status=TaskStatus.PAUSED)
        request = TaskManualRequestQueue(
            task_id=task.id,
            request_type="freeform_prompt",
            raw_prompt_text="Continue",
            requested_by=user.id,
            status=status,
        )
        db_session.add(request)
        await db_session.commit()
        key = f"lock:{task.id}:manual_queue"
        await redis_client.set(key, "old-owner", ex=3600)
        async with keep_session_heartbeat(redis_client, task.id):
            removed = await clear_recovered_manual_queue_lock(db_session, redis_client, task.id)
        assert removed is (status == ManualRequestStatus.QUEUED)
        assert bool(await redis_client.exists(key)) is (status == ManualRequestStatus.PROCESSING)

    async def test_redis_failure(
        self, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
        docker = AsyncMock(return_value="")
        monkeypatch.setattr(disk_cleanup, "run_docker", docker)
        monkeypatch.setattr("services.disk_cleanup.cleanup_docker_images", AsyncMock())
        monkeypatch.setattr("services.disk_cleanup.cleanup_build_cache", AsyncMock())
        monkeypatch.setattr(disk_cleanup, "cleanup_session_files", AsyncMock(return_value={}))
        redis = AsyncMock()
        redis.set.side_effect = ResponseError("MISCONF")
        result = await disk_cleanup.cleanup_disk(db_session, redis, force=True)
        assert docker.await_count == 3
        assert (tmp_path / ".disk-maintenance" / "cleanup.json").exists()
        assert result["finished_at"]

    async def test_abandoned_exports(
        self, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repository = uuid.uuid4()
        root = tmp_path / test_build_cache.CACHE_DIRECTORY / str(repository)
        warm = root / str(repository) / ("a" * 64)
        warm.mkdir(parents=True)
        (warm / "blob").write_text("keep")
        staging = warm.with_name("b" * 64 + "." + str(uuid.uuid4()) + ".next")
        staging.mkdir()
        (staging / "blob").write_text("remove")
        age(staging)
        (root / test_build_cache.LAST_USED_FILE).touch()
        monkeypatch.setattr(test_build_cache, "resolve_repos_root", lambda: tmp_path)
        await test_build_cache.cleanup_build_cache(db_session)
        assert warm.exists() and not staging.exists()

    @pytest.mark.parametrize("error_type", [RuntimeError, ConnectError])
    async def test_image_failure(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error_type: type[Exception],
    ) -> None:
        monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(test_build_cache, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(disk_cleanup, "sample_filesystems", lambda: ([sample(50)], []))
        monkeypatch.setattr(disk_cleanup, "run_docker", AsyncMock())
        monkeypatch.setattr(
            "services.disk_cleanup.cleanup_docker_images",
            AsyncMock(side_effect=error_type("Docker unavailable")),
        )
        observed = []

        async def sessions(
            *args: object, settings: SystemSettings, **kwargs: object
        ) -> dict[str, int]:
            observed.append(settings.session_temp_retention_hours)
            return {"failed": 0}

        monkeypatch.setattr(disk_cleanup, "cleanup_session_files", sessions)
        report = await disk_cleanup.cleanup_disk(db_session, AsyncMock(), force=True)
        assert observed == [24]
        assert report["status"] == "failed"
        assert report["steps"][-1] == {"step": "build_cache", "status": "success", "error": None}
        assert (tmp_path / ".disk-maintenance" / "cleanup.json").exists()


class TestCleanupApi:
    async def test_admin_required(self, authed_client: AsyncClient) -> None:
        response = await authed_client.post("/monitoring/disk/cleanup?dry_run=false")
        assert response.status_code == 403

    async def test_preview(
        self, admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        preview = AsyncMock(return_value={"status": "success", "dry_run": True})
        runner = AsyncMock()
        monkeypatch.setattr("api.monitoring.cleanup_disk", preview)
        monkeypatch.setattr(disk_cleanup, "run_cleanup_job", runner)
        response = await admin_client.post("/monitoring/disk/cleanup")
        assert response.status_code == 200
        assert preview.call_args.kwargs["dry_run"] is True
        runner.assert_not_awaited()

    async def test_worker_dispatch(
        self, admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        submit = Mock(return_value=SimpleNamespace(id="job"))
        monkeypatch.setattr("tasks.periodic.cleanup_disk_space.apply_async", submit)
        response = await admin_client.post("/monitoring/disk/cleanup?dry_run=false")
        assert response.json() == {"status": "queued", "job_id": "job"}
        submit.assert_called_once_with(retry=False)

    async def test_broker_failure(
        self, admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "tasks.periodic.cleanup_disk_space.apply_async",
            Mock(side_effect=ResponseError("MISCONF")),
        )
        response = await admin_client.post("/monitoring/disk/cleanup?dry_run=false")
        assert response.status_code == 503
        assert "systemd" in response.json()["error"]["message"]


class TestDiskMonitoring:
    async def test_disk_notification_only_on_state_change(
        self,
        db_session: AsyncSession,
        redis_client: Redis,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        free = [8]

        def samples() -> tuple[list[FilesystemSample], list[str]]:
            return [
                FilesystemSample(
                    path="/data",
                    device=1,
                    total_bytes=50 * 1024**3,
                    free_bytes=free[0] * 1024**3,
                    free_inodes=500,
                    total_inodes=1000,
                )
            ], []

        monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(disk_cleanup, "sample_filesystems", samples)
        monkeypatch.setattr(disk_cleanup, "cleanup_disk", AsyncMock(return_value={}))
        notify = AsyncMock()
        monkeypatch.setattr("services.disk_cleanup.notify_admins", notify)
        await disk_cleanup.monitor_disk(db_session, redis_client)
        await disk_cleanup.monitor_disk(db_session, redis_client)
        assert notify.await_count == 1
        free[0] = 12
        await disk_cleanup.monitor_disk(db_session, redis_client)
        assert notify.await_count == 2

    async def test_cleanup_failure(
        self, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(disk_cleanup, "sample_filesystems", lambda: ([sample(50)], []))
        monkeypatch.setattr(
            disk_cleanup, "cleanup_disk", AsyncMock(side_effect=OSError("unavailable"))
        )
        snapshot = await disk_cleanup.monitor_disk(db_session, AsyncMock())
        assert snapshot.level == "normal"
        assert disk_cleanup.read_state("snapshot.json")["level"] == "normal"
