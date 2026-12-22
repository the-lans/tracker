"""Оценка безопасной очистки кеша перед допуском проверки."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from services import disk_cleanup
from services import test_disk_cleanup as cleanup
from services.disk_monitor import GIB
from tests.disk_support import sample


def cache_row(**changes: Any) -> dict[str, Any]:
    return {
        "ID": "old-cache",
        "Size": 3 * GIB,
        "InUse": False,
        "Shared": False,
        "LastUsedAt": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
        **changes,
    }


@pytest.fixture
def setup_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], AsyncMock]:
    monkeypatch.setattr(disk_cleanup, "resolve_repos_root", lambda: tmp_path)
    docker = AsyncMock()
    docker.get.return_value = {"BuildCache": [cache_row()]}
    context = AsyncMock()
    context.__aenter__.return_value = docker
    monkeypatch.setattr(cleanup, "DockerImages", lambda: context)
    monkeypatch.setattr(cleanup, "cache_filesystems", AsyncMock(return_value={1}))
    monkeypatch.setattr(cleanup, "sample_filesystems", lambda: ([sample(7)], []))
    prune = AsyncMock(return_value="")
    monkeypatch.setattr(cleanup, "run_docker", prune)
    return {
        "disk": {
            "required_free_bytes": 10 * GIB,
            "filesystems": [sample(7).model_dump()],
            "errors": [],
        }
    }, prune


class TestAdmissionCacheCleanup:
    @pytest.mark.parametrize(
        "changes",
        [
            {"InUse": True},
            {"Shared": True},
            {"Shared": None},
            {"Size": "3GB"},
            {"LastUsedAt": "invalid"},
            {"LastUsedAt": datetime.now(UTC).isoformat()},
            {"LastUsedAt": "2020-01-01T00:00:00"},
            {"Size": -1},
        ],
    )
    def test_ignores_unsafe_or_unknown_cache(self, changes: dict[str, Any]) -> None:
        assert (
            cleanup.reclaimable_cache({"BuildCache": [cache_row(**changes)]}, datetime.now(UTC))
            == 0
        )

    def test_counts_unique_old_unused_unshared_cache(
        self,
    ) -> None:
        row = cache_row()
        assert (
            cleanup.reclaimable_cache({"BuildCache": [row, row, None]}, datetime.now(UTC))
            == 3 * GIB
        )

    async def test_cleans_only_when_sufficient_and_remeasures(
        self, setup_cleanup: tuple[dict[str, Any], AsyncMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        details, prune = setup_cleanup
        snapshots: Iterator[tuple[list[Any], list[str]]] = iter(
            [([sample(7)], []), ([sample(10)], [])]
        )
        monkeypatch.setattr(cleanup, "sample_filesystems", lambda: next(snapshots))
        result = await cleanup.cleanup_for_admission(details)
        assert result["status"] == "cleaned" and result["freed_bytes"] == 3 * GIB
        prune.assert_awaited_once_with(
            "builder", "prune", "-f", "--filter", "until=24h", check=True
        )
        assert (await cleanup.cleanup_for_admission(details))["status"] == "skipped"
        assert prune.await_count == 1

    @pytest.mark.parametrize(
        "case",
        [
            "insufficient",
            "other_disk",
            "inode",
            "missing",
            "already_free",
            "changed",
            "measurement_error",
        ],
    )
    async def test_does_not_clean_when_it_cannot_help(
        self,
        case: str,
        setup_cleanup: tuple[dict[str, Any], AsyncMock],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        details, prune = setup_cleanup
        if case == "insufficient":
            details["disk"]["required_free_bytes"] = 11 * GIB
        elif case == "other_disk":
            monkeypatch.setattr(cleanup, "cache_filesystems", AsyncMock(return_value={2}))
        elif case == "inode":
            details["disk"]["filesystems"] = [sample(7, inode_ratio=0.001).model_dump()]
        elif case == "missing":
            details["disk"]["errors"] = ["/data"]
        elif case == "already_free":
            monkeypatch.setattr(cleanup, "sample_filesystems", lambda: ([sample(12)], []))
        elif case == "changed":
            monkeypatch.setattr(cleanup, "sample_filesystems", lambda: ([sample(6)], []))
        else:
            monkeypatch.setattr(cleanup, "sample_filesystems", lambda: ([], ["/data"]))
        result = await cleanup.cleanup_for_admission(details)
        assert result["status"] == "skipped" and result["reason"]
        prune.assert_not_awaited()

    async def test_common_lock_excludes_concurrent_cleanup(
        self,
        setup_cleanup: tuple[dict[str, Any], AsyncMock],
    ) -> None:
        details, prune = setup_cleanup
        with disk_cleanup.cleanup_lock() as owned:
            assert owned
            assert (await cleanup.cleanup_for_admission(details))["status"] == "skipped"
        prune.assert_not_awaited()

    async def test_failure_is_safe_and_rate_limited(
        self, setup_cleanup: tuple[dict[str, Any], AsyncMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        details, prune = setup_cleanup
        context = AsyncMock()
        context.__aenter__.side_effect = RuntimeError("daemon unavailable")
        monkeypatch.setattr(cleanup, "DockerImages", lambda: context)
        assert (await cleanup.cleanup_for_admission(details))["status"] == "unavailable"
        assert (await cleanup.cleanup_for_admission(details))["status"] == "skipped"
        assert context.__aenter__.await_count == 1
        prune.assert_not_awaited()

    async def test_maps_only_normal_local_volumes_to_docker_disk(
        self,
    ) -> None:
        docker = AsyncMock()
        docker.get.side_effect = [
            {"DockerRootDir": "/var/lib/docker"},
            {
                "Mounts": [
                    {"Type": "volume", "Name": "repos", "Destination": "/data"},
                    {"Type": "bind", "Source": "/other", "Destination": "/external"},
                    {"Type": "bind", "Source": "/other", "Destination": "/data/external"},
                    {"Type": "volume", "Name": "nfs", "Destination": "/network"},
                ]
            },
            {
                "Driver": "local",
                "Options": None,
                "Mountpoint": "/var/lib/docker/volumes/repos/_data",
            },
            {
                "Driver": "local",
                "Options": {"type": "nfs"},
                "Mountpoint": "/var/lib/docker/volumes/nfs/_data",
            },
        ]
        samples = [
            dict(sample(7).model_dump(), path=p, device=d)
            for p, d in [
                ("/", 1),
                ("/data/repos", 2),
                ("/external", 3),
                ("/network", 4),
                ("/data/external", 5),
            ]
        ]
        assert await cleanup.cache_filesystems(docker, samples) == {1, 2}
