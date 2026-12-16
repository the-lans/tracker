"""
Кэш слоёв тестовых сборок на общем томе, вне доступного агенту каталога задачи.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.test_runs import TestRun
from services.task_workspace import resolve_repos_root

logger = get_logger("test_build_cache")
CACHE_DIRECTORY = ".test-build-cache"
LOCK_DIRECTORY = ".test-build-cache-locks"
LAST_USED_FILE = "last-used"
DEFAULT_RETENTION_HOURS = 24


@contextmanager
def _cache_lock(task_id: uuid.UUID, *, shared: bool = False) -> Iterator[bool]:
    root = resolve_repos_root() / LOCK_DIRECTORY
    root.mkdir(parents=True, exist_ok=True)
    with (root / f"{task_id}.lock").open("a") as handle:
        try:
            fcntl.flock(handle, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _valid_index(path: Path) -> bool:
    try:
        data = json.loads((path / "index.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("manifests"), list)


def cache_state(repository_id: uuid.UUID) -> str:
    """Наличие пригодного локального кэша, а не гарантия попадания слоёв."""
    directory = resolve_repos_root() / CACHE_DIRECTORY / str(repository_id) / str(repository_id)
    return (
        "available"
        if any(
            _valid_index(path)
            for path in directory.glob("*")
            if len(path.name.removesuffix(".previous")) == 64
            and all(c in "0123456789abcdef" for c in path.name.removesuffix(".previous"))
        )
        else "cold"
    )


def _configure_cache(*, run: TestRun, manifest: Path, root: Path) -> list[tuple[Path, Path]]:
    config: dict[str, Any] = json.loads(manifest.read_text())
    exports = []
    for name, service in config["services"].items():
        build = service.get("build")
        if not isinstance(build, dict):
            continue
        # Имя сервиса не используется как путь или фрагмент CSV-параметра BuildKit.
        key = hashlib.sha256(name.encode()).hexdigest()
        path = root / str(run.repository_id) / key
        previous = path.with_name(path.name + ".previous")
        source = path if _valid_index(path) else previous
        if _valid_index(source):
            build["cache_from"] = [f"type=local,src={source}"]
        staging = path.with_name(path.name + f".{run.id}.next")
        if staging.exists():
            # Повтор после аварии удаляет только staging того же прогона.
            shutil.rmtree(staging)
        build["cache_to"] = [f"type=local,dest={staging},mode=max,ignore-error=true"]
        exports.append((path, staging))
    temporary = manifest.with_suffix(".cache.json")
    try:
        temporary.touch(mode=0o600)
        temporary.write_text(json.dumps(config))
        temporary.replace(manifest)
    finally:
        temporary.unlink(missing_ok=True)
    return exports


def _publish_cache(exports: list[tuple[Path, Path]]) -> None:
    for path, staging in exports:
        if not _valid_index(staging):
            continue
        previous = path.with_name(path.name + ".previous")
        try:
            # Завершаем восстановление прерванной публикации под EX, не у читателей.
            if previous.exists() and not _valid_index(path):
                if path.exists():
                    shutil.rmtree(path)
                previous.rename(path)
            if previous.exists():
                shutil.rmtree(previous)
            if path.exists():
                path.rename(previous)
            staging.rename(path)
            if previous.exists():
                shutil.rmtree(previous)
        except OSError:
            if not path.exists() and previous.exists():
                previous.rename(path)
            logger.warning("test_build_cache_export_failed")


@contextmanager
def build_cache(*, run: TestRun, manifest: Path) -> Iterator[str]:
    """Общие читатели, отдельный staging и короткая исключительная публикация."""
    root = resolve_repos_root() / CACHE_DIRECTORY / str(run.repository_id)
    marker: Path | None = None
    exports: list[tuple[Path, Path]] = []
    try:
        with ExitStack() as stack:
            try:
                if "," in str(root):
                    raise ValueError("Путь к кэшу содержит разделитель CSV")
                owned = stack.enter_context(_cache_lock(run.repository_id, shared=True))
                if owned:
                    root.mkdir(parents=True, exist_ok=True)
                    marker = root / LAST_USED_FILE
                    marker.touch()
                    exports = _configure_cache(run=run, manifest=manifest, root=root)
            except (OSError, ValueError, KeyError) as exc:
                logger.warning(
                    "test_build_cache_unavailable", task_id=str(run.task_id), error=str(exc)
                )
            yield (
                "available"
                if any(
                    _valid_index(path) or _valid_index(path.with_name(path.name + ".previous"))
                    for path, _ in exports
                )
                else "cold"
                if exports
                else "unavailable"
            )
        # Пока хотя бы один читатель использует старые blobs, ничего не заменяем.
        if exports:
            try:
                with _cache_lock(run.repository_id) as owned:
                    if owned:
                        _publish_cache(exports)
            except OSError:
                logger.warning(
                    "test_build_cache_export_failed", repository_id=str(run.repository_id)
                )
    finally:
        for _, staging in exports:
            if staging.exists():
                shutil.rmtree(staging)
        if marker is not None:
            try:
                marker.touch()
            except OSError:
                logger.warning("test_build_cache_touch_failed", task_id=str(run.task_id))


async def cleanup_build_cache(db: AsyncSession, *, now: datetime | None = None) -> None:
    root = resolve_repos_root() / CACHE_DIRECTORY
    if not root.exists():
        return
    # Цикл: system_settings → task_cleanup → test_runs → test_build_cache.
    from services.system_settings import get_system_settings

    settings = await get_system_settings(db)
    threshold = (now or datetime.now(UTC)) - timedelta(hours=settings.test_build_cache_ttl_hours)
    directories = {}
    for path in root.iterdir():
        try:
            task_id = uuid.UUID(path.name)
        except ValueError:
            continue
        if path.is_dir() and not path.is_symlink():
            directories[task_id] = path
    if not directories:
        return
    for task_id, path in directories.items():
        try:
            with _cache_lock(task_id) as owned:
                if not owned:
                    continue
                # Завершившийся аварийно экспорт не должен жить вечно в тёплом кэше.
                for staging in path.glob("*/*.next"):
                    if (
                        re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f-]{36}\.next", staging.name)
                        and staging.is_dir()
                        and not staging.is_symlink()
                        and not staging.parent.is_symlink()
                        and datetime.fromtimestamp(staging.stat().st_mtime, UTC) < threshold
                    ):
                        shutil.rmtree(staging)
                        logger.info("test_build_cache_staging_removed", repository_id=str(task_id))
                marker = path / LAST_USED_FILE
                modified = datetime.fromtimestamp(
                    marker.stat().st_mtime if marker.exists() else path.stat().st_mtime, UTC
                )
                if modified < threshold:
                    shutil.rmtree(path)
                    logger.info("test_build_cache_removed", repository_id=str(task_id))
        except OSError as exc:
            logger.warning("test_build_cache_cleanup_failed", task_id=str(task_id), error=str(exc))
