"""Повторное использование слоёв без зависимости от UUID прогона."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from db.models.test_runs import TestRun as Run
from services import system_settings
from services import test_build_cache as cache


class TestBuildCache:
    def test_shared_cache(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
        repo = uuid.uuid4()
        run = Run(id=uuid.uuid4(), task_id=uuid.uuid4(), repository_id=repo)
        manifest = tmp_path / "compose.json"

        def reset() -> None:
            manifest.write_text(json.dumps({"services": {"app": {"build": {"context": "source"}}}}))

        reset()
        with cache.build_cache(run=run, manifest=manifest):
            build = json.loads(manifest.read_text())["services"]["app"]["build"]
            assert "cache_from" not in build
            path = Path(build["cache_to"][0].split("dest=", 1)[1].split(",", 1)[0])
            path.mkdir(parents=True, exist_ok=True)
            (path / "index.json").write_text('{"manifests": []}')
        reset()
        run.task_id = uuid.uuid4()
        with cache.build_cache(run=run, manifest=manifest):
            build = json.loads(manifest.read_text())["services"]["app"]["build"]
            assert build["cache_from"] == [
                f"type=local,src={path.with_name(path.name.split('.')[0])}"
            ]

    def test_busy_cache(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
        repo = uuid.uuid4()
        run = Run(id=uuid.uuid4(), task_id=uuid.uuid4(), repository_id=repo)
        manifest = tmp_path / "compose.json"
        original = '{"services":{"app":{"build":{"context":"source"}}}}'
        manifest.write_text(original)
        with cache._cache_lock(repo) as held:
            assert held
            with cache.build_cache(run=run, manifest=manifest):
                assert manifest.read_text() == original

    @pytest.mark.parametrize("shared", [False, True])
    async def test_expiry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
    ) -> None:

        monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(
            system_settings,
            "get_system_settings",
            AsyncMock(return_value=SimpleNamespace(test_build_cache_ttl_hours=24)),
        )
        now = datetime.now(UTC)
        fresh, expired, active = [uuid.uuid4() for _ in range(3)]
        for key, age in ((fresh, 23), (expired, 25), (active, 25)):
            folder = tmp_path / cache.CACHE_DIRECTORY / str(key)
            folder.mkdir(parents=True)
            marker = folder / cache.LAST_USED_FILE
            marker.touch()
            past = (now - timedelta(hours=age)).timestamp()
            os.utime(marker, (past, past))
        with cache._cache_lock(active, shared=shared) as held:
            assert held
            await cache.cleanup_build_cache(AsyncMock(), now=now)
        assert (tmp_path / cache.CACHE_DIRECTORY / str(fresh)).exists()
        assert not (tmp_path / cache.CACHE_DIRECTORY / str(expired)).exists()
        assert (tmp_path / cache.CACHE_DIRECTORY / str(active)).exists()
