"""
Ежедневный бэкап в S3 (`backup_to_s3`, раздел 20.4 ТЗ).

Порядок: блокировка → проверка свободного места → дамп БД и метаданные →
потоковая упаковка volume, сжатие и шифрование → загрузка → проверка
загруженного объекта (размер и SHA-256) → инструкция и скрипт
восстановления рядом в папке → удаление копий сверх `retention_count`.
Старые копии удаляются только после того, как новая загружена и проверена:
сбой на любом шаге оставляет хранилище как было. Промежуточные файлы
удаляются в любом случае.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from app_logging.app_logs import write_app_log
from app_logging.config import get_logger
from db.models.backups import BackupRun
from db.models.enums import AppLogLevel, BackupRunKind, BackupRunStatus
from services.backup.archive import _SPOOL_MAX_BYTES, ArchiveOptions
from services.backup.bundle import (
    RESTORE_GUIDE_NAME,
    RESTORE_SCRIPT_NAME,
    BundleRequest,
    BundleSources,
    bundle_name,
    restore_guide,
    restore_script,
)
from services.backup.components import COMPONENTS
from services.backup.dump import DumpCommandFactory
from services.backup.files import sha256_file, tree_size
from services.backup.retention import load_retention
from services.backup.runs import (
    BACKUP_LOCK_WAIT_SECONDS,
    BackupError,
    backup_lock,
    close_interrupted_runs,
    complete_run,
    fail_run,
    failure_message,
    start_run,
)
from services.backup.selection import BackupSelection
from services.backup.storage import BACKUP_SUFFIX, S3Storage
from services.backup.stream_bundle import STREAM_BACKUP_SUFFIX, build_streamed_backup
from services.notifications import NotificationEvent

if TYPE_CHECKING:
    import uuid

    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from services.backup.settings import BackupConfig

logger = get_logger("backup_runner")

# Один итоговый архив; отдельно резервируем дамп и снимок одного живого файла.
_MEBIBYTE = 1024 * 1024
SPACE_MARGIN_BYTES = 512 * _MEBIBYTE
_MARKDOWN_TYPE = "text/markdown; charset=utf-8"
_SHELL_TYPE = "text/x-shellscript; charset=utf-8"
_APP_LOG_SOURCE = "backup.s3"


@dataclass(frozen=True, slots=True)
class BackupEnvironment:
    """
    Где брать данные и где собирать копию; в тестах — свои пути и команда дампа.
    """

    staging: Path
    sources: BundleSources
    engine: AsyncEngine
    dump_command: DumpCommandFactory
    archive_options: ArchiveOptions
    lock_wait_seconds: float = BACKUP_LOCK_WAIT_SECONDS
    max_duration_seconds: float = 2 * 60 * 60


def clear_staging(staging: Path) -> None:
    """
    Остатки прерванного запуска: под блокировкой staging никто больше не трогает.
    """
    staging.mkdir(parents=True, exist_ok=True)
    for child in staging.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def required_space(sources: BundleSources) -> int:
    data = max(
        (
            tree_size(
                sources.component_dir(component),
                maximum=True,
                selection=BackupSelection(
                    root=sources.component_dir(component),
                    component=component.name,
                    excludes=component.all_excludes,
                    expired_paths=tuple(sources.expired_paths.get(component.name, ())),
                    archive_cutoff=sources.archive_cutoff,
                    file_cutoffs=sources.file_cutoffs.get(component.name, {}),
                    protected_paths=tuple(sources.protected_paths.get(component.name, ())),
                ),
            )
            for component in COMPONENTS
            if sources.component_dir(component).is_dir()
        ),
        default=0,
    )
    return (data if data > _SPOOL_MAX_BYTES else 0) + SPACE_MARGIN_BYTES


def ensure_space(staging: Path, required: int) -> None:
    free = shutil.disk_usage(staging).free
    if free < required:
        raise BackupError(
            f"Недостаточно места для копии: нужно {required // _MEBIBYTE} МиБ, "
            f"свободно {free // _MEBIBYTE} МиБ",
        )


async def verify_upload(storage: S3Storage, name: str, *, size: int, sha256: str) -> None:
    stored = await storage.head(name)
    if stored is None:
        raise BackupError("Загруженная копия не найдена в хранилище")
    if stored.size != size or stored.sha256 != sha256:
        raise BackupError("Загруженная копия не совпадает с локальной (размер или SHA-256)")


async def rotate(storage: S3Storage, *, keep: int, current: str) -> list[str]:
    """
    Удаляет самые старые копии сверх `keep`; только что загруженную — никогда.
    """
    names = [storage.name_of(stored) for stored in await storage.list_backups()]
    if current not in names:
        names.append(current)
        names.sort()
    legacy = [name for name in names if name.endswith(BACKUP_SUFFIX)]
    protected_legacy = legacy[-1] if legacy and current.endswith(STREAM_BACKUP_SUFFIX) else None
    excess = names[: max(len(names) - keep, 0)]
    deleted = []
    for name in excess:
        if name == current or name == protected_legacy:
            continue
        await storage.delete(name)
        deleted.append(name)
    if deleted:
        logger.info("backup_rotated", deleted=len(deleted), kept=keep)
    return deleted


async def _upload_guides(storage: S3Storage, config: BackupConfig) -> None:
    await storage.put_text(RESTORE_GUIDE_NAME, restore_guide(config), content_type=_MARKDOWN_TYPE)
    await storage.put_text(RESTORE_SCRIPT_NAME, restore_script(), content_type=_SHELL_TYPE)


@dataclass(frozen=True, slots=True)
class _Uploaded:
    name: str
    size: int
    sha256: str
    manifest: dict[str, Any]


async def _make_and_upload_streamed(
    *,
    config: BackupConfig,
    storage: S3Storage,
    environment: BackupEnvironment,
    started_at: datetime,
    run_id: uuid.UUID,
) -> _Uploaded:
    staging = environment.staging
    name = bundle_name(started_at) + STREAM_BACKUP_SUFFIX
    clear_staging(staging)
    # Дамп БД тоже занимает staging, хотя его нет среди файловых volume.
    async with environment.engine.connect() as connection:
        database_bytes = await connection.scalar(
            sa.text("SELECT pg_database_size(current_database())")
        )
        retention = await load_retention(connection, started_at)
    # Исторический сжатый размер — ориентир; запись дополнительно защищена резервом.

    async with environment.engine.connect() as connection:
        previous_size = await connection.scalar(
            sa.select(BackupRun.size_bytes)
            .where(
                BackupRun.kind == BackupRunKind.BACKUP,
                BackupRun.status.in_((BackupRunStatus.SUCCESS, BackupRunStatus.WARNING)),
                BackupRun.size_bytes.is_not(None),
            )
            .order_by(BackupRun.started_at.desc())
            .limit(1)
        )
    selected_sources = replace(
        environment.sources,
        expired_paths=retention.paths,
        file_cutoffs=retention.file_cutoffs,
        protected_paths=retention.protected_paths,
        archive_cutoff=(
            started_at - timedelta(days=retention.settings["log_archive_retention_days"])
        ).timestamp(),
    )
    scratch = await asyncio.to_thread(required_space, selected_sources)
    ensure_space(staging, int(previous_size or 0) + int(database_bytes or 0) + scratch)
    await storage.ensure_folder()
    encrypted = staging / name
    if not config.passphrase:
        raise BackupError("Не задан пароль шифрования")
    bundle = await build_streamed_backup(
        BundleRequest(
            staging=staging,
            started_at=started_at,
            sources=environment.sources,
            config=config,
            archive_options=environment.archive_options,
            run_id=run_id,
            object_key=storage.key(name),
        ),
        engine=environment.engine,
        dump_command=environment.dump_command,
        target=encrypted.with_name(encrypted.name + ".partial"),
        reserve_bytes=SPACE_MARGIN_BYTES,
    )
    encrypted.with_name(encrypted.name + ".partial").replace(encrypted)
    shutil.rmtree(bundle.directory)
    size = encrypted.stat().st_size
    digest = await asyncio.to_thread(sha256_file, encrypted)
    await storage.upload(encrypted, name, sha256=digest)
    await verify_upload(storage, name, size=size, sha256=digest)
    await _upload_guides(storage, config)
    return _Uploaded(name=name, size=size, sha256=digest, manifest=bundle.manifest)


async def _make_and_upload(
    *,
    config: BackupConfig,
    storage: S3Storage,
    environment: BackupEnvironment,
    started_at: datetime,
    run_id: uuid.UUID,
) -> _Uploaded:
    try:
        async with asyncio.timeout(environment.max_duration_seconds):
            return await _make_and_upload_streamed(
                config=config,
                storage=storage,
                environment=environment,
                started_at=started_at,
                run_id=run_id,
            )
    except TimeoutError as exc:
        raise BackupError("Создание копии превысило допустимую длительность") from exc


_BYTES_IN_MEGABYTE = 1024 * 1024


def _success_detail(name: str, size: int, *, skipped_count: int) -> str:
    detail = f"Копия {name}, {size / _BYTES_IN_MEGABYTE:.1f} МБ"
    if skipped_count:
        detail += f"; пропущено файлов: {skipped_count}"
    return detail


def _details(manifest: dict[str, Any], deleted: list[str]) -> dict[str, Any]:
    return {
        "tracker_commit": manifest["tracker_commit"],
        "alembic_version": manifest["database"]["alembic_version"],
        "tables": len(manifest["database"]["table_counts"]),
        "components": manifest["components"],
        "rotated": deleted,
    }


async def run_backup(
    *,
    db_session: AsyncSession,
    redis_client: Redis,
    config: BackupConfig,
    storage: S3Storage,
    environment: BackupEnvironment,
    started_at: datetime,
) -> BackupRun:
    """
    Снимает и загружает копию; сбой — `BackupError` и уведомление администраторам.
    """
    run = await start_run(db_session, kind=BackupRunKind.BACKUP)
    try:
        async with backup_lock(redis_client, wait_seconds=environment.lock_wait_seconds):
            await close_interrupted_runs(db_session, current=run)
            try:
                uploaded = await _make_and_upload(
                    config=config,
                    storage=storage,
                    environment=environment,
                    started_at=started_at,
                    run_id=run.id,
                )
                deleted = await rotate(storage, keep=config.retention_count, current=uploaded.name)
            finally:
                clear_staging(environment.staging)
    except Exception as exc:  # noqa: BLE001 — любой сбой закрывает запуск и уведомляет администраторов
        message = failure_message(exc)
        await fail_run(db_session, run, message=message, event=NotificationEvent.BACKUP_FAILED)
        raise BackupError(message) from exc
    skipped = uploaded.manifest["skipped_files"]
    status = BackupRunStatus.WARNING if skipped else BackupRunStatus.SUCCESS
    await complete_run(
        db_session,
        run,
        status=status,
        event=NotificationEvent.BACKUP_SUCCEEDED,
        detail=_success_detail(uploaded.name, uploaded.size, skipped_count=len(skipped)),
        object_key=storage.key(uploaded.name),
        size_bytes=uploaded.size,
        sha256=uploaded.sha256,
        skipped_files=skipped,
        details=_details(uploaded.manifest, deleted),
    )
    if skipped:
        await write_app_log(
            level=AppLogLevel.WARNING,
            source=_APP_LOG_SOURCE,
            message=f"Копия загружена, пропущено файлов: {len(skipped)}",
            context={"object_key": storage.key(uploaded.name), "skipped": skipped[:50]},
        )
    logger.info("backup_uploaded", object_key=storage.key(uploaded.name), size=uploaded.size)
    return run
