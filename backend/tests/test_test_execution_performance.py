"""Регрессии CPU, старых профилей и параллельного кеша без тестового приложения."""

from __future__ import annotations

import asyncio
import json
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from db.models.test_runs import TestRun as Run
from services import docker_mounts
from services import test_build_cache as cache
from services import test_service_pool as pool
from services.test_container_memory import container_memory
from services.test_profile import detect_pool_adapter
from services.test_profile_types import TestProfile as Profile
from services.test_pytest_diagnostics import reporter_volume
from services.test_resources import MIB, limit_test_services
from services.test_resources import TestResourceBudget as Budget


@pytest.mark.parametrize("main", [None, "app"])
def test_cpu_aliases_removed_without_losing_isolation(main: str | None) -> None:
    services: dict[str, Any] = {
        "app": {
            "cpus": 0.1,
            "cpuset": "0",
            "cpu_quota": 1000,
            "cpu_period": 100000,
            "cpu_count": 1,
            "cpu_percent": 20,
            "cpu_rt_runtime": 100,
            "cpu_rt_period": 1000,
            "cpu_shares": 16,
            "pids_limit": 32,
            "deploy": {"resources": {"limits": {"cpus": "0.1"}, "reservations": {"cpus": "0.1"}}},
        }
    }
    limit_test_services(services, Budget(512 * MIB, 1, 128), main_service=main)
    app = services["app"]
    assert {k for k in app if k.startswith("cpu")} == {"cpu_shares"}
    assert app["cpu_shares"] == 1024 and app["pids_limit"] == 32
    assert "cpus" not in app["deploy"]["resources"]["limits"]
    assert "cpus" not in app["deploy"]["resources"]["reservations"]


@pytest.mark.parametrize(
    "paths,expected",
    [
        (["app/shop_service/settings.py"], "shop-service"),
        (["app/core/settings.py", "app/external/clients/redis_client.py"], "master-api"),
        (["app/core/settings.py"], None),
    ],
)
def test_legacy_adapter_uses_files(tmp_path: Path, paths: list[str], expected: str | None) -> None:
    for path in paths:
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    assert detect_pool_adapter(tmp_path) == expected


def test_separate_time_budgets() -> None:
    assert Profile(timeout_seconds=900).total_timeout_seconds == 2100
    assert (
        Profile(timeout_seconds=900, preparation_timeout_seconds=120).total_timeout_seconds == 1320
    )
    with pytest.raises(ValueError):
        Profile(preparation_timeout_seconds=0)


@pytest.fixture
def cached_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
    repo = uuid.uuid4()

    def make() -> tuple[Run, Path]:
        run = Run(id=uuid.uuid4(), task_id=uuid.uuid4(), repository_id=repo)
        manifest = tmp_path / f"{run.id}.json"
        manifest.write_text(json.dumps({"services": {"app": {"build": {"context": "source"}}}}))
        return run, manifest

    def export(manifest: Path, content: str) -> Path:
        build = json.loads(manifest.read_text())["services"]["app"]["build"]
        stage = Path(build["cache_to"][0].split("dest=", 1)[1].split(",", 1)[0])
        stage.mkdir(parents=True)
        (stage / "index.json").write_text(json.dumps({"manifests": [content]}))
        return stage

    run, manifest = make()
    with cache.build_cache(run=run, manifest=manifest):
        export(manifest, "initial")
    return make, export


def test_parallel_cache_readers_preserve_published_cache(cached_build: Any) -> None:
    make, export = cached_build
    first, a = make()
    second, b = make()
    with cache.build_cache(run=first, manifest=a) as state_a:
        build_a = json.loads(a.read_text())["services"]["app"]["build"]
        source = Path(build_a["cache_from"][0].split("src=", 1)[1])
        with cache.build_cache(run=second, manifest=b) as state_b:
            build_b = json.loads(b.read_text())["services"]["app"]["build"]
            assert state_a == state_b == "available"
            assert build_a["cache_from"] == build_b["cache_from"]
            assert build_a["cache_to"] != build_b["cache_to"]
            stage_b = export(b, "second")
        assert not stage_b.exists()
        assert json.loads((source / "index.json").read_text())["manifests"] == ["initial"]
        stage_a = export(a, "first")
    assert not stage_a.exists()
    assert json.loads((source / "index.json").read_text())["manifests"] == ["first"]


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_failed_cache_keeps_previous_and_cleans_staging(
    cached_build: Any, failure: type[BaseException]
) -> None:
    make, export = cached_build
    run, manifest = make()
    with pytest.raises(failure):
        with cache.build_cache(run=run, manifest=manifest):
            build = json.loads(manifest.read_text())["services"]["app"]["build"]
            source = Path(build["cache_from"][0].split("src=", 1)[1])
            stage = export(manifest, "failed")
            raise failure()
    assert not stage.exists()
    assert json.loads((source / "index.json").read_text())["manifests"] == ["initial"]


async def test_existing_pool_cpu_updated_without_recreation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pool,
        "owned",
        AsyncMock(
            return_value={
                "HostConfig": {"NanoCpus": 500000000},
                "State": {"Running": True},
            }
        ),
    )
    monkeypatch.setattr(pool, "_wait_ready", AsyncMock())
    monkeypatch.setattr(pool, "write_json", lambda *_: None)
    monkeypatch.setattr(pool, "read_json", lambda *_: {})
    monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
    docker = AsyncMock()
    await pool._ensure_service(docker=docker, key="postgres", name="test-pool", auth={})
    updates = [call.args for call in docker.await_args_list if "--cpus=0" in call.args]
    assert len(updates) == 1 and "--cpus=0" in updates[0]
    assert all(call.args[0] not in {"run", "rm"} for call in docker.await_args_list)


@pytest.mark.parametrize(
    "suffix,expected", [("", None), (" 100 25 123000", 123000), (" - - -", None)]
)
async def test_cgroup_cpu_counters_optional(suffix: str, expected: int | None) -> None:
    identity = "a" * 64
    measured = await container_memory(
        AsyncMock(return_value=f"{identity} 100 200{suffix}"), [identity]
    )
    assert measured[identity].total_bytes == 300
    assert measured[identity].cpu_throttled_usec == expected


def test_retry_cleans_only_its_own_stale_cache(cached_build: Any) -> None:
    make, export = cached_build
    run, manifest = make()
    root = manifest.parent / cache.CACHE_DIRECTORY / str(run.repository_id)
    cache._configure_cache(run=run, manifest=manifest, root=root)
    stage = export(manifest, "interrupted")
    other = stage.with_name(stage.name.replace(str(run.id), str(uuid.uuid4())))
    other.mkdir()
    with cache.build_cache(run=run, manifest=manifest) as state:
        assert state == "available"
        assert not stage.exists()
        assert other.exists()


async def test_single_container_scan_filters_before_inspect() -> None:
    from services.test_container_memory import read_test_memory

    rows = [
        {
            "id": c * 64,
            "name": name,
            "pool": "",
            "run": run,
            "environment": "",
            "agent": "",
            "service": "",
        }
        for c, name, run in [
            ("a", "app", "run"),
            ("b", "buildx_buildkit_tracker-check-example", ""),
            ("c", "other-service", ""),
        ]
    ]
    inspect = [
        {
            "id": r["id"],
            "name": "/" + r["name"],
            "running": True,
            "labels": {"tracker.test_run": "run"},
        }
        for r in rows[:2]
    ]
    docker = AsyncMock(
        side_effect=[
            "\n".join(map(json.dumps, rows)),
            "\n".join(map(json.dumps, inspect)),
            f"{'a' * 64} 100 200 100 20 500\n{'b' * 64} 300 400 0 0 0",
        ]
    )
    samples = await read_test_memory(docker)
    assert len(samples) == 2
    assert samples[0].memory.cpu_throttled_usec == 500
    assert len([c for c in docker.await_args_list if c.args[0] == "ps"]) == 1
    assert "c" * 64 not in docker.await_args_list[1].args


def test_failed_publication_restores_previous_valid_generation(
    cached_build: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, export = cached_build
    run, manifest = make()
    root = manifest.parent / cache.CACHE_DIRECTORY / str(run.repository_id) / str(run.repository_id)
    published = next(root.glob("*/index.json")).parent
    previous = published.with_name(published.name + ".previous")
    published.rename(previous)
    published.mkdir()
    (published / "index.json").write_text("незавершённый индекс")
    rename = Path.rename
    with cache.build_cache(run=run, manifest=manifest):
        stage = export(manifest, "new")

        def fail_stage(path: Path, target: Any) -> Path:
            if path == stage:
                raise OSError("недоступна запись")
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", fail_stage)
    assert json.loads((published / "index.json").read_text())["manifests"] == ["initial"]
    assert not stage.exists()


class TestReporterVolume:
    @pytest.mark.parametrize("kind", ["host", "bind", "volume"])
    @pytest.mark.parametrize("occupied", [False, True])
    async def test_external_volume(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, occupied: bool
    ) -> None:
        mount = (
            None
            if kind == "host"
            else docker_mounts.RootMount(kind, "tracker_task_repos", "/host/repos")
        )
        monkeypatch.setattr(docker_mounts, "resolve_root_mount", AsyncMock(return_value=mount))
        directory = tmp_path / "run"
        directory.mkdir()
        volumes = (
            {
                "tracker_task_repos": {"name": "user-data"},
                "tracker_task_repos-reporter": {"external": True, "name": "other-data"},
            }
            if occupied
            else {}
        )
        original = deepcopy(volumes)
        reporter = await reporter_volume(directory, tmp_path, volumes=volumes)
        assert reporter["read_only"] is True
        assert reporter["target"] == "/opt/tracker-pytest"
        assert all(volumes[key] == value for key, value in original.items())
        if kind == "volume":
            assert reporter["type"] == "volume"
            assert volumes[reporter["source"]] == {"external": True, "name": "tracker_task_repos"}
            assert reporter["volume"] == {"subpath": "run/pytest-reporter", "nocopy": True}
            assert len(volumes) == len(original) + 1
        else:
            assert reporter["type"] == "bind" and volumes == original
            expected = (
                directory / "pytest-reporter"
                if kind == "host"
                else Path("/host/repos/run/pytest-reporter")
            )
            assert reporter["source"] == str(expected)
        repeated = await reporter_volume(directory, tmp_path, volumes=volumes)
        assert repeated == reporter  # Повтор не создаёт ещё одно объявление тома.
