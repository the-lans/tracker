"""
Формат v2: один сжатый TAR/GPG, без промежуточных архивов томов.
"""

from __future__ import annotations

import asyncio
import json
import tarfile
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from db.queries.knowledge import protect_collection
from services.backup.archive import ArchiveOptions, SkippedFile, archive_into
from services.backup.bundle import (
    AFTER_RESTORE_SQL_NAME,
    ENV_NAME,
    MANIFEST_NAME,
    RESTORE_GUIDE_NAME,
    RESTORE_SCRIPT_NAME,
    TIMESTAMP_FORMAT,
    BundleError,
    BundleRequest,
    BundleResult,
    _copy_env,
    _file_entry,
    after_restore_sql,
    bundle_name,
    restore_guide,
    restore_script,
    tracker_commit,
)
from services.backup.components import COMPONENTS
from services.backup.crypto_gpg import encrypt_stream
from services.backup.dump import DumpCommandFactory, DumpResult, dump_database
from services.backup.files import with_disk_reserve
from services.backup.retention import RetentionPlan
from services.backup.stream_format import (
    CHECKSUM_FILES,
    CONTROL_FILES,
    MAX_CHECKSUM_LINE_BYTES,
    MAX_CONTROL_BYTES,
    STREAM_CHECKSUMS,
    STREAM_FORMAT_VERSION,
)

STREAM_BACKUP_SUFFIX = ".tar.gz.gpg"
STREAM_GZIP_LEVEL = 6
RESTORE_SCRIPT_MODE = 0o755
SELECTION_POLICY = "essential-data-v3"


def _archive_components(
    *,
    tar: tarfile.TarFile,
    request: BundleRequest,
    directory: Path,
    options: ArchiveOptions,
    retention: RetentionPlan,
    record: Callable[[str, str], None],
) -> tuple[list[dict[str, Any]], list[SkippedFile]]:
    components: list[dict[str, Any]] = []
    skipped: list[SkippedFile] = []
    for component in COMPONENTS:
        source = request.sources.component_dir(component)
        if not source.is_dir():
            if component.required:
                raise BundleError(f"Нет данных {component.name}: источник не подключён")
            components.append({"name": component.name, "present": False})
            continue
        tar.inodes.clear()  # type: ignore[attr-defined]  # Не создавать hardlink между разными томами.
        stats = archive_into(
            tar=tar,
            root=source,
            component=component.name,
            prefix=f"{directory.name}/volumes/{component.name}",
            record=record,
            options=replace(
                options,
                excludes=component.all_excludes,
                expired_paths=tuple(retention.paths.get(component.name, ())),
                archive_cutoff=(
                    request.started_at
                    - timedelta(days=retention.settings["log_archive_retention_days"])
                ).timestamp(),
                file_cutoffs=retention.file_cutoffs.get(component.name, {}),
                protected_paths=tuple(retention.protected_paths.get(component.name, ())),
            ),
        )
        skipped.extend(stats.skipped)
        components.append(
            {
                "name": component.name,
                "present": True,
                "files": stats.files,
                "bytes": stats.bytes,
                "excluded_paths": stats.excluded_paths,
                "prefix": f"volumes/{component.name}",
            }
        )
    return components, skipped


def _write_metadata(
    *,
    directory: Path,
    request: BundleRequest,
    dump: DumpResult,
    database_entry: dict[str, Any],
    database_size: int | None,
    components: list[dict[str, Any]],
    skipped: list[SkippedFile],
) -> dict[str, Any]:
    (directory / AFTER_RESTORE_SQL_NAME).write_text(
        after_restore_sql(
            run_id=request.run_id,
            object_key=request.object_key,
            skipped=skipped,
            finished_at=datetime.now(UTC),
        )
        + "\n"
        + "".join(dump.retention.statements)
    )
    (directory / RESTORE_SCRIPT_NAME).write_text(restore_script())
    (directory / RESTORE_SCRIPT_NAME).chmod(RESTORE_SCRIPT_MODE)
    (directory / RESTORE_GUIDE_NAME).write_text(restore_guide(request.config))
    manifest = {
        "format_version": STREAM_FORMAT_VERSION,
        "selection_policy": SELECTION_POLICY,
        "retention": {**dump.retention.manifest(), "filtered_rows": dump.filtered_rows},
        "created_at": request.started_at.isoformat(),
        "tracker_commit": tracker_commit(),
        "database": {
            "name": dump.database,
            "user": dump.user,
            "alembic_version": dump.alembic_version,
            "table_counts": dump.table_counts,
            "source_size_bytes": database_size,
            **database_entry,
        },
        "components": components,
        "skipped_files": [item.as_dict() for item in skipped],
    }
    (directory / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


async def build_streamed_backup(
    request: BundleRequest,
    *,
    engine: AsyncEngine,
    dump_command: DumpCommandFactory,
    target: Path,
    reserve_bytes: int,
) -> BundleResult:
    directory = request.staging / bundle_name(request.started_at)
    directory.mkdir()
    _copy_env(request.sources, directory)
    dump_path = directory / f"tracker-{request.started_at.strftime(TIMESTAMP_FORMAT)}.sql.gz"
    cancelled = threading.Event()
    async with engine.begin() as protection:
        await protect_collection(protection)
        dump = await with_disk_reserve(
            dump_database(
                engine=engine,
                target=dump_path,
                command_factory=dump_command,
                as_of=request.started_at,
            ),
            request.staging,
            reserve_bytes,
        )
        database_size = await protection.scalar(
            sa.text("SELECT pg_database_size(current_database())")
        )
        database_entry = await asyncio.to_thread(_file_entry, dump_path)
        options = replace(
            request.archive_options,
            spool_dir=request.staging,
            cancelled=cancelled,
            min_free_bytes=reserve_bytes,
        )

        def produce(output: BinaryIO) -> dict[str, Any]:
            checksum_path = directory / STREAM_CHECKSUMS
            with (
                checksum_path.open("w") as sums,
                tarfile.open(fileobj=output, mode="w|gz", compresslevel=STREAM_GZIP_LEVEL) as tar,
            ):

                def record(name: str, digest: str) -> None:
                    relative = name.removeprefix(directory.name + "/")
                    line = (
                        json.dumps({"name": relative, "sha256": digest}, ensure_ascii=False) + "\n"
                    )
                    if len(line.encode()) > MAX_CHECKSUM_LINE_BYTES:
                        raise BundleError("Слишком длинная строка контрольных сумм")
                    sums.write(line)

                def add(path: Path, *, checksum: bool = True) -> None:
                    if (
                        path.name in CONTROL_FILES - CHECKSUM_FILES
                        and path.stat().st_size > MAX_CONTROL_BYTES
                    ):
                        raise BundleError(f"Слишком большие метаданные: {path.name}")
                    name = f"{directory.name}/{path.name}"
                    tar.add(path, arcname=name, recursive=False)
                    if checksum:
                        record(name, _file_entry(path)["sha256"])

                tar.add(directory, arcname=directory.name, recursive=False)
                add(directory / ENV_NAME)
                add(dump_path)
                components, skipped = _archive_components(
                    tar=tar,
                    request=request,
                    directory=directory,
                    options=options,
                    retention=dump.retention,
                    record=record,
                )
                manifest = _write_metadata(
                    directory=directory,
                    request=request,
                    dump=dump,
                    database_entry=database_entry,
                    database_size=database_size,
                    components=components,
                    skipped=skipped,
                )
                for name in (
                    AFTER_RESTORE_SQL_NAME,
                    RESTORE_SCRIPT_NAME,
                    RESTORE_GUIDE_NAME,
                    MANIFEST_NAME,
                ):
                    add(directory / name)
                sums.flush()
                add(checksum_path, checksum=False)
            return manifest

        manifest = await encrypt_stream(
            produce,
            target,
            passphrase=request.config.passphrase or "",
            cancelled=cancelled,
            reserve_bytes=reserve_bytes,
        )
    return BundleResult(
        directory=directory,
        manifest=manifest,
        skipped=[SkippedFile(**entry) for entry in manifest["skipped_files"]],
    )
