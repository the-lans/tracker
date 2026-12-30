"""
Контроль диска, безопасное удаление и повторный допуск сборки.
"""

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from db.models.settings import SystemSettings
from db.models.test_runs import TestRun
from services import disk_cleanup, test_runs
from services import disk_monitor as disk
from services import test_admission as admission
from services import test_service_pool as pool
from services.session_file_cleanup import _clean, remove_old_directory
from services.task_passes import remove_directory
from services.test_service_pool import write_json
from services.volume_usage import docker_storage_summary
from tests.disk_support import age, sample


class TestDiskAdmission:
    @pytest.mark.parametrize(
        ("free", "expected"), [(12, "normal"), (8, "warning"), (4, "critical"), (1, "emergency")]
    )
    def test_thresholds(self, free: int, expected: str) -> None:
        settings = SystemSettings(disk_warning_gib=10, disk_critical_gib=5, disk_emergency_gib=2)
        assert disk.disk_level([sample(free)], settings) == expected

    def test_inode_exhaustion_is_critical(self) -> None:
        assert (
            disk.disk_level(
                [sample(20, inode_ratio=0.001)],
                SystemSettings(disk_warning_gib=10, disk_critical_gib=5, disk_emergency_gib=2),
            )
            == "critical"
        )

    def test_concurrent_build_reserve(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(disk, "sample_filesystems", lambda: ([sample(8.5)], []))
        assert disk.build_disk_reason(admission.Policy())[0] is None
        assert disk.build_disk_reason(admission.Policy(), reservations=1)[0] is not None

    def test_missing_disk_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(disk, "sample_filesystems", lambda: ([], ["/data"]))
        assert disk.build_disk_reason(admission.Policy())[0]

    async def test_admission_recovers_with_hysteresis(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr("services.test_run_lock.resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(0, {})))
        monkeypatch.setattr(admission, "observe_startup", lambda *_: False)
        free = [4]
        monkeypatch.setattr(disk, "sample_filesystems", lambda: ([sample(free[0])], []))
        run = uuid.uuid4()
        profile = {"runner_image": "tracker-session:test", "memory_reservation_mb": 128}

        async def acquire() -> tuple[dict[str, Any] | None, str | None]:
            return await admission.acquire(
                docker=AsyncMock(),
                run_id=run,
                profile=profile,
                build=True,
                limits=admission.Policy(),
            )

        ticket, reason = await acquire()
        assert ticket is None and reason and "диске" in reason
        free[0] = 9
        ticket, reason = await acquire()
        assert ticket is None and reason and "восстановления" in reason
        free[0] = 12
        ticket, reason = await acquire()
        assert ticket is not None and reason is None

    async def test_slot_wait_does_not_request_disk_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "root", lambda: tmp_path)
        monkeypatch.setattr("services.test_run_lock.resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(disk, "sample_filesystems", lambda: ([sample(50)], []))
        write_json(
            tmp_path / "tickets.json",
            {
                str(uuid.uuid4()): {"slot": i, "memory": 128 * 1024**2, "stage": "run"}
                for i in range(3)
            },
        )
        details: dict[str, Any] = {}
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={"runner_image": "tracker-session:test"},
            build=True,
            limits=admission.Policy(),
            diagnostics=details,
        )
        assert ticket is None and reason and "слота" in reason
        assert not details.get("disk_pressure")
        monkeypatch.setattr(disk, "sample_filesystems", lambda: ([sample(1)], []))
        details = {}
        _, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={"runner_image": "tracker-session:test"},
            build=True,
            limits=admission.Policy(),
            diagnostics=details,
        )
        assert reason and "слота" in reason and not details.get("disk_pressure")

    @pytest.mark.parametrize("disk_pressure", [False, True])
    async def test_cleanup_on_disk_pressure(
        self, monkeypatch: pytest.MonkeyPatch, disk_pressure: bool
    ) -> None:
        run = TestRun(
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            status="queued",
            execution_result=None,
            cancel_requested=False,
            profile={},
            check="unit",
            resource_usage={},
        )
        db = AsyncMock()
        db.get.return_value = run

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncMock]:
            yield db

        @contextmanager
        def lock(*args: object) -> Iterator[bool]:
            yield True

        async def acquire(
            *args: object,
            diagnostics: dict[str, Any],
            **kwargs: object,
        ) -> tuple[None, str]:
            diagnostics["disk"] = {"filesystems": [sample(50).model_dump()]}
            if disk_pressure:
                diagnostics["disk_pressure"] = True
            return None, "Waiting"

        cleanup = AsyncMock()
        monkeypatch.setattr(test_runs, "execution_lock", lock)
        monkeypatch.setattr(test_runs, "async_session_factory", session)
        monkeypatch.setattr(test_runs, "prepare_admission_profile", AsyncMock())
        monkeypatch.setattr(admission, "acquire", acquire)
        monkeypatch.setattr(test_runs, "_defer_for_resources", AsyncMock(return_value=True))
        monkeypatch.setattr(disk_cleanup, "request_cleanup_for_wait", cleanup)
        assert await test_runs._execute_attempt(run.id) is None
        assert cleanup.await_count == int(disk_pressure)

    async def test_successful_cleanup_rechecks_admission(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = TestRun(
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            status="queued",
            execution_result=None,
            cancel_requested=False,
            profile={},
            check="unit",
            resource_usage={},
        )
        db = AsyncMock()
        db.get.return_value = run

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncMock]:
            yield db

        @contextmanager
        def lock(*args: object) -> Iterator[bool]:
            yield True

        calls = 0

        async def acquire(
            *args: object, diagnostics: dict[str, Any], **kwargs: object
        ) -> tuple[dict[str, Any] | None, str | None]:
            nonlocal calls
            calls += 1
            if calls == 1:
                diagnostics["disk_pressure"] = True
                return None, "Мало места"
            return {"decision": {}}, None

        async def cleanup(details: dict[str, Any]) -> None:
            details["cache_cleanup"] = {"status": "cleaned", "freed_bytes": 123}

        execute = AsyncMock(return_value=True)
        defer = AsyncMock()
        monkeypatch.setattr(test_runs, "execution_lock", lock)
        monkeypatch.setattr(test_runs, "async_session_factory", session)
        monkeypatch.setattr(test_runs, "prepare_admission_profile", AsyncMock())
        monkeypatch.setattr(admission, "acquire", acquire)
        monkeypatch.setattr(test_runs, "_defer_for_resources", defer)
        monkeypatch.setattr(test_runs, "_execute_owned_attempt", execute)
        monkeypatch.setattr(disk_cleanup, "request_cleanup_for_wait", cleanup)
        assert await test_runs._execute_attempt(run.id) is True
        assert calls == 2
        execute.assert_awaited_once_with(
            run.id,
            admission={"decision": {"cache_cleanup": {"status": "cleaned", "freed_bytes": 123}}},
        )
        defer.assert_not_awaited()

    async def test_insufficient_cache_reason_is_visible(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = TestRun(
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            status="queued",
            execution_result=None,
            cancel_requested=False,
            profile={},
            check="unit",
            resource_usage={},
        )
        db = AsyncMock()
        db.get.return_value = run

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncMock]:
            yield db

        @contextmanager
        def lock(*args: object) -> Iterator[bool]:
            yield True

        async def acquire(
            *args: object, diagnostics: dict[str, Any], **kwargs: object
        ) -> tuple[None, str]:
            diagnostics["disk_pressure"] = True
            return None, "Мало места"

        async def cleanup(details: dict[str, Any]) -> None:
            details["cache_cleanup"] = {
                "status": "skipped",
                "reason": "Кеша недостаточно",
                "deficit_bytes": 3 * disk.GIB,
                "reclaimable_bytes": disk.GIB,
            }

        defer = AsyncMock(return_value=True)
        monkeypatch.setattr(test_runs, "execution_lock", lock)
        monkeypatch.setattr(test_runs, "async_session_factory", session)
        monkeypatch.setattr(test_runs, "prepare_admission_profile", AsyncMock())
        monkeypatch.setattr(admission, "acquire", acquire)
        monkeypatch.setattr(test_runs, "_defer_for_resources", defer)
        monkeypatch.setattr(disk_cleanup, "request_cleanup_for_wait", cleanup)
        assert await test_runs._execute_attempt(run.id) is None
        assert defer.await_args is not None
        reason = defer.await_args.args[1]
        assert "Кеша недостаточно" in reason and "3.00 ГиБ" in reason and "1.00 ГиБ" in reason


class TestSessionFiles:
    def test_preserves_history(self, tmp_path: Path) -> None:
        session = tmp_path / "session"
        cache = session / "codex" / ".tmp" / ".staging"
        cache.mkdir(parents=True)
        history = session / "history.jsonl"
        history.write_text("context")
        file = cache / "old"
        file.write_text("old")
        age(cache)
        cutoff = datetime.now(UTC) - timedelta(days=3)
        assert remove_old_directory(cache, root=tmp_path, cutoff=cutoff, dry_run=True) == 3
        assert file.exists()
        assert remove_old_directory(cache, root=tmp_path, cutoff=cutoff) == 3
        assert history.read_text() == "context"
        cache.mkdir()
        (cache / "fresh").write_text("fresh")
        assert remove_old_directory(cache, root=tmp_path, cutoff=cutoff) == 0
        assert cache.exists()

    def test_cleanup_rejects_symlink_parent(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "data").write_text("keep")
        root = tmp_path / "root"
        root.mkdir()
        (root / "link").symlink_to(outside, target_is_directory=True)
        age(outside)
        assert remove_old_directory(root / "link", root=root, cutoff=datetime.now(UTC)) == 0
        assert (outside / "data").exists()

    @pytest.mark.parametrize("installed", [False, True])
    async def test_preserves_plugins(self, tmp_path: Path, installed: bool) -> None:
        home = tmp_path / "session" / "codex"
        cache = home / ".tmp" / "plugins"
        cache.mkdir(parents=True)
        (cache / "catalog").write_text("catalog")
        (home / ".tmp" / "plugins.sha").write_text("hash")
        (home / "skills").mkdir()
        (home / "skills" / "rule").write_text("keep")
        if installed:
            (home / "plugins").mkdir()
            (home / "plugins" / "installed").write_text("keep")
        age(home / ".tmp")
        removed = await _clean(home.parent, tmp_path, datetime.now(UTC) - timedelta(days=3), False)
        assert removed == (0 if installed else 7)
        assert cache.exists() is installed
        assert (home / "skills" / "rule").read_text() == "keep"

    async def test_removal_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def denied(*args: object, **kwargs: object) -> None:
            raise PermissionError("denied")

        monkeypatch.setattr("services.task_passes.shutil.rmtree", denied)
        with pytest.raises(PermissionError):
            await remove_directory(tmp_path / "session")

    async def test_preserves_linked_catalog(self, tmp_path: Path) -> None:
        home = tmp_path / "session" / "codex"
        cache = home / ".tmp" / "plugins"
        cache.mkdir(parents=True)
        (cache / "skill").write_text("keep")
        skills = home / "skills"
        skills.mkdir()
        (skills / "linked").symlink_to(cache / "skill")
        age(cache)
        assert (
            await _clean(home.parent, tmp_path, datetime.now(UTC) - timedelta(days=3), False) == 0
        )
        assert (skills / "linked").read_text() == "keep"


class TestDiskMonitoring:
    def test_stale_monitor_is_not_shown_as_healthy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
        snapshot = disk.DiskSnapshot(
            measured_at=datetime.now(UTC) - timedelta(hours=1),
            level="normal",
            filesystems=[sample(12)],
        )
        (disk_cleanup.state_root() / "snapshot.json").write_text(snapshot.model_dump_json())
        cached = disk_cleanup.read_disk_snapshot()
        assert cached and cached["level"] == "unknown"

    def test_reclaimable_cache(self) -> None:
        summary = docker_storage_summary(
            {
                "LayersSize": 1000,
                "BuildCache": [
                    {"Size": 100, "InUse": False, "Shared": True},
                    {"Size": 50, "InUse": False, "Shared": False},
                    {"Size": 30, "InUse": True, "Shared": False},
                ],
            }
        )
        assert summary.image_layers_bytes == 1000
        assert summary.build_cache_bytes == 180
        assert summary.unused_unshared_cache_bytes == 50

    async def test_preserves_newer_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
        redis = AsyncMock()
        now = datetime.now(UTC)
        recent = disk.DiskSnapshot(measured_at=now, level="normal", filesystems=[sample(12)])
        old = disk.DiskSnapshot(
            measured_at=now - timedelta(minutes=10), level="warning", filesystems=[sample(8)]
        )
        await disk_cleanup.store_state(
            redis, "snapshot.json", disk.DISK_SNAPSHOT_KEY, recent.model_dump(mode="json")
        )
        await disk_cleanup.store_state(
            redis, "snapshot.json", disk.DISK_SNAPSHOT_KEY, old.model_dump(mode="json")
        )
        assert disk_cleanup.read_state("snapshot.json")["level"] == "normal"


class TestDockerStorage:
    def test_volume_breakdown(self) -> None:
        summary = docker_storage_summary(
            {
                "Volumes": [
                    {"Name": "tracker_redis_data", "UsageData": {"Size": 100}},
                    {"Name": "tracker_postgres_data", "UsageData": {"Size": 500}},
                ],
                "Containers": [{"SizeRw": 12}, {"SizeRw": 8}],
            }
        )
        assert summary.volumes_bytes == 600
        assert summary.containers_writable_bytes == 20
        assert [(volume.name, volume.size_bytes) for volume in summary.volumes] == [
            ("tracker_postgres_data", 500),
            ("tracker_redis_data", 100),
        ]

    @pytest.mark.parametrize("size", [None, -1, "100", True])
    def test_unknown_sizes(self, size: object) -> None:
        summary = docker_storage_summary(
            {
                "Volumes": [{"Name": "db", "UsageData": {"Size": size}}],
                "Containers": [{"SizeRw": size}],
            }
        )
        assert summary.volumes[0].size_bytes is None
        assert summary.volumes_bytes is None
        assert summary.containers_writable_bytes is None

    @pytest.mark.parametrize("data,expected", [({}, None), ({"Volumes": [], "Containers": []}, 0)])
    def test_empty_storage(self, data: dict[str, Any], expected: int | None) -> None:
        summary = docker_storage_summary(data)
        assert summary.volumes == []
        assert summary.volumes_bytes == expected
        assert summary.containers_writable_bytes == expected
