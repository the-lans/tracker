"""
Технические файлы неактивных сессий; сообщения и черновики не удаляются.
"""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, cast

import sqlalchemy as sa
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app_logging.config import get_logger
from db.models.chats import Chat
from db.models.tasks import Task
from db.queries.parent_summaries import summary_in_progress
from services.claude_config import resolve_sessions_root
from services.container_monitor import stop_task_session_containers
from services.session_heartbeat import SessionAlreadyOwnedError, keep_session_heartbeat
from services.task_codes import validate_task_code
from services.test_service_pool import read_json, write_json
from services.volume_usage import directory_size

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.settings import SystemSettings


logger = get_logger("session_file_cleanup")

CANDIDATE_LIMIT = 100
MODEL_CLEANUP_SECONDS = 60
PROGRESS_FILE = ".disk-maintenance/session-progress.json"


def remove_old_directory(path: Path, *, root: Path, cutoff: datetime, dry_run: bool = False) -> int:
    """
    Только каталог внутри ожидаемого корня, без симлинков и свежих записей.
    """
    if path.is_symlink() or not path.is_dir() or not path.resolve().is_relative_to(root.resolve()):
        return 0
    # Симлинк в любом родительском компоненте также запрещён.
    if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
        return 0
    for entry in chain((path,), path.rglob("*")):
        if entry.lstat().st_mtime >= cutoff.timestamp():
            return 0
    size = directory_size(path) or 0
    if not dry_run:
        shutil.rmtree(path)
    return size


def _save_progress(path: Path, progress: dict[str, str | None]) -> None:
    # ENOSPC не должен мешать удалению файлов, которое освободит место.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, progress)
    except OSError as exc:
        logger.warning("session_cleanup_progress_failed", error_type=type(exc).__name__)


def _candidate_query(
    model: type[Task] | type[Chat],
    *,
    cutoff: datetime,
    cursor: uuid.UUID | None,
) -> sa.Select[uuid.UUID]:
    query = sa.select(model.id).where(model.updated_at < cutoff)
    if model is Task:
        query = query.where(Task.status.in_(["done", "failed", "archived"]))
    else:
        query = query.where(
            Chat.generation_status.in_(["idle", "failed"]),
            sa.or_(
                Chat.delivery_status.is_(None),
                Chat.delivery_status.notin_(["sending", "unknown"]),
            ),
            Chat.draft == "",
            sa.func.jsonb_array_length(Chat.draft_attachments) == 0,
            sa.func.jsonb_array_length(Chat.prompt_attachments) == 0,
            Chat.reply_prompt == "",
        )
    if cursor is not None:
        query = query.where(model.id > cursor)
    return query.order_by(model.id).limit(CANDIDATE_LIMIT)


async def cleanup_session_files(
    db: AsyncSession, redis: Redis, *, settings: SystemSettings, dry_run: bool = False
) -> dict[str, int]:
    root = resolve_sessions_root()
    now = datetime.now(UTC)
    temp_cutoff = now - timedelta(hours=settings.session_temp_retention_hours)
    retention_days = settings.chat_session_retention_days
    # Отдельный курсор и бюджет для задач и чатов, общий mutex держит вызывающий код.
    progress_path = root / PROGRESS_FILE
    progress = read_json(progress_path)
    result = {"removed_bytes": 0, "candidates": 0, "busy": 0, "failed": 0}
    # DB блокировка не позволяет запустить новую генерацию одновременно с удалением.
    for model in (Task, Chat):
        deadline = time.monotonic() + MODEL_CLEANUP_SECONDS
        key = model.__tablename__
        try:
            cursor = uuid.UUID(progress[key]) if progress.get(key) else None
        except (ValueError, TypeError):
            cursor = None
        cutoff = (
            temp_cutoff
            if model is Task or not retention_days
            else max(temp_cutoff, now - timedelta(days=retention_days))
        )
        ids = list(await db.scalars(_candidate_query(model, cutoff=cutoff, cursor=cursor)))
        await db.commit()
        if not ids and not dry_run:
            progress[key] = None
            _save_progress(progress_path, progress)
        for id in ids:
            if time.monotonic() > deadline:
                break
            if not dry_run:
                progress[key] = str(id)
                _save_progress(progress_path, progress)
            row = await db.scalar(
                sa.select(model)
                .where(model.id == id, model.updated_at < cutoff)
                .with_for_update(skip_locked=True)
            )
            row = cast(Task | Chat | None, row)
            if row is None:
                continue
            try:
                if isinstance(row, Task):
                    if row.status not in (
                        "done",
                        "failed",
                        "archived",
                    ) or await summary_in_progress(db, id):
                        result["busy"] += 1
                        continue
                    validate_task_code(row.code)
                    if not (root / row.code).is_dir():
                        continue
                    async with keep_session_heartbeat(redis, id):
                        if not dry_run:
                            await stop_task_session_containers(id)
                        result["removed_bytes"] += await _clean(
                            root / row.code, root, temp_cutoff, dry_run
                        )
                else:
                    if (
                        row.generation_status not in ("idle", "failed")
                        or row.delivery_status in ("sending", "unknown")
                        or row.draft.strip()
                        or row.draft_attachments
                        or row.prompt_attachments
                        or row.reply_prompt.strip()
                    ):
                        result["busy"] += 1
                        continue
                    path = root / "chats" / str(id)
                    if retention_days and row.updated_at < now - timedelta(days=retention_days):
                        size = await asyncio.to_thread(
                            remove_old_directory,
                            path,
                            root=root,
                            cutoff=now - timedelta(days=retention_days),
                            dry_run=dry_run,
                        )
                        result["removed_bytes"] += size
                        if not dry_run and not path.exists() and not path.is_symlink():
                            await db.execute(
                                sa.update(Chat)
                                .where(Chat.id == id)
                                .values(session_id=None, updated_at=row.updated_at)
                            )
                    else:
                        result["removed_bytes"] += await _clean(path, root, temp_cutoff, dry_run)
                result["candidates"] += 1
            except SessionAlreadyOwnedError:
                result["busy"] += 1
            except (OSError, RuntimeError, RedisError, SQLAlchemyError) as exc:
                await db.rollback()
                result["failed"] += 1
                logger.warning(
                    "session_file_cleanup_failed", object_id=str(id), error_type=type(exc).__name__
                )
            finally:
                await db.commit()
    return result


async def _clean(path: Path, root: Path, cutoff: datetime, dry_run: bool) -> int:
    home = path / "codex"
    temporary = home / ".tmp"
    removed = await asyncio.to_thread(
        remove_old_directory, temporary / ".staging", root=root, cutoff=cutoff, dry_run=dry_run
    )
    # Копия каталога marketplace восстанавливается клиентом. Установленные плагины
    # и конфигурации с прямыми ссылками на этот каталог не затрагиваем.
    installed = home / "plugins"
    config = home / "config.toml"
    if home.is_symlink() or temporary.is_symlink() or config.is_symlink():
        return removed
    if installed.is_symlink() or (
        installed.exists() and any(p.is_file() or p.is_symlink() for p in installed.rglob("*"))
    ):
        return removed
    if config.exists() and ".tmp/plugins" in config.read_text():
        return removed
    marker = temporary / "plugins.sha"
    if marker.is_symlink() or (marker.exists() and marker.stat().st_mtime >= cutoff.timestamp()):
        return removed
    catalog = temporary / "plugins"
    skills = home / "skills"
    if skills.is_symlink() or any(
        link.is_symlink() and link.resolve().is_relative_to(catalog.resolve())
        for link in skills.rglob("*")
    ):
        return removed
    existed = catalog.is_dir() and not catalog.is_symlink()
    size = await asyncio.to_thread(
        remove_old_directory, catalog, root=root, cutoff=cutoff, dry_run=dry_run
    )
    if existed and not catalog.exists() and not dry_run:
        marker.unlink(missing_ok=True)
    return removed + size
