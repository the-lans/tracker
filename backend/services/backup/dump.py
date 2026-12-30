"""
Дамп БД для копии (раздел 20.4 ТЗ): `pg_dump --format=plain` → `gzip`, тот
же формат, что у контейнера `backup` и `install.sh --restore`.

Число строк каждой таблицы и версия схемы снимаются в том же снимке БД, что
и дамп (`pg_export_snapshot` → `pg_dump --snapshot`): еженедельная проверка
сверяет с ними восстановленную базу, и запись, добавленная во время бэкапа,
не даёт ложного расхождения.

Права (`GRANT`) в дамп не попадают: на новом сервере роли SFTP-шлюза ещё нет
до первого старта backend, а её права заново выдаёт entrypoint при каждом
старте (`sftp_gateway/db_role.py`).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import sqlalchemy as sa

from app_logging.config import get_logger
from services.backup.dump_filter import CopyFilter, retention_rules
from services.backup.retention import RetentionPlan, load_retention

if TYPE_CHECKING:
    from sqlalchemy.engine import URL
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

logger = get_logger("backup_dump")

DUMP_ATTEMPTS = 3
DUMP_RETRY_DELAY_SECONDS = 30.0
DUMP_CHUNK_BYTES = 1024**2
_PG_DUMP_ARGS = ("--format=plain", "--no-privileges")
_DEFAULT_PG_PORT = 5432


class DumpError(Exception):
    """Дамп не снят — причина без пароля БД."""


@dataclass(frozen=True, slots=True)
class DumpCommand:
    argv: list[str]
    env: dict[str, str]


# По идентификатору снимка — команда pg_dump, которая пишет дамп в stdout.
DumpCommandFactory = Callable[[str], DumpCommand]


@dataclass(frozen=True, slots=True)
class DumpResult:
    path: Path
    retention: RetentionPlan
    filtered_rows: dict[str, int]
    alembic_version: str | None
    table_counts: dict[str, int]
    database: str
    user: str


def pg_dump_command(url: URL) -> DumpCommandFactory:
    """
    pg_dump образа backend; параметры подключения — через окружение `PG*`, не argv.
    """
    env = {
        "PGHOST": url.host or "localhost",
        "PGPORT": str(url.port or _DEFAULT_PG_PORT),
        "PGUSER": url.username or "",
        "PGPASSWORD": url.password or "",
        "PGDATABASE": url.database or "",
    }

    def build(snapshot: str) -> DumpCommand:
        return DumpCommand(
            argv=["pg_dump", *_PG_DUMP_ARGS, f"--snapshot={snapshot}"],
            env={**os.environ, **env},
        )

    return build


def pg_dump_args(snapshot: str) -> list[str]:
    """
    Аргументы pg_dump для своей команды (тесты: `docker exec … pg_dump`).
    """
    return [*_PG_DUMP_ARGS, f"--snapshot={snapshot}"]


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _snapshot_state(connection: AsyncConnection) -> tuple[str, str | None, dict[str, int]]:
    snapshot = (await connection.execute(sa.text("SELECT pg_export_snapshot()"))).scalar_one()
    tables = (
        await connection.execute(
            sa.text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename",
            ),
        )
    ).scalars()
    counts: dict[str, int] = {}
    for table in list(tables):
        counts[table] = (
            await connection.execute(sa.text(f"SELECT count(*) FROM {_quote_identifier(table)}"))
        ).scalar_one()
    version = None
    if "alembic_version" in counts:
        version = (
            await connection.execute(sa.text("SELECT version_num FROM alembic_version"))
        ).scalar_one_or_none()
    return str(snapshot), version, counts


async def _run_pg_dump(command: DumpCommand, target: Path, filtering: CopyFilter) -> dict[str, int]:
    """
    pg_dump → отбор COPY по тому же снимку → gzip, без открытого дампа.
    """
    processes: list[asyncio.subprocess.Process] = []
    error_reader: asyncio.Task[bytes] | None = None
    try:
        with target.open("wb") as output:
            compression = await asyncio.create_subprocess_exec(
                "gzip",
                "-9",
                "-c",
                stdin=asyncio.subprocess.PIPE,
                stdout=output,
            )
            processes.append(compression)
            dumping = await asyncio.create_subprocess_exec(
                *command.argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=command.env,
            )
            processes.append(dumping)
            assert dumping.stdout is not None and dumping.stderr is not None
            assert compression.stdin is not None
            error_reader = asyncio.create_task(dumping.stderr.read())
            pending = b""
            while chunk := await dumping.stdout.read(DUMP_CHUNK_BYTES):
                pending += chunk
                end = pending.rfind(b"\n")
                if end < 0:
                    continue
                block, pending = pending[:end], pending[end + 1 :]
                selected = b"".join(filtering.line(line + b"\n") for line in block.split(b"\n"))
                compression.stdin.write(selected)
                await compression.stdin.drain()
            if pending:
                compression.stdin.write(filtering.line(pending))
                await compression.stdin.drain()
            compression.stdin.close()
            stderr = await error_reader
            await dumping.wait()
            await compression.wait()
            if dumping.returncode != 0:
                raise DumpError(
                    f"pg_dump завершился с кодом {dumping.returncode}: {stderr.decode()}"
                )
            if compression.returncode != 0:
                raise DumpError(f"gzip завершился с кодом {compression.returncode}")
            if filtering.table is not None:
                raise DumpError("Оборванная секция COPY в дампе")
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if error_reader is not None and not error_reader.done():
            error_reader.cancel()
            await asyncio.gather(error_reader, return_exceptions=True)
    return dict(filtering.skipped)


async def _dump_once(
    engine: AsyncEngine,
    target: Path,
    command_factory: DumpCommandFactory,
    as_of: datetime,
) -> DumpResult:
    async with engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="REPEATABLE READ")
        async with connection.begin():
            snapshot, version, counts = await _snapshot_state(connection)
            # Снимок жив, пока открыта эта транзакция.
            retention = await load_retention(connection, as_of)
            rules = await retention_rules(connection, retention)
            filtered = await _run_pg_dump(
                command_factory(snapshot), target, CopyFilter(rules, retention.redactions)
            )
            for table, count in filtered.items():
                counts[table] -= count
            for table, count in retention.count_adjustments.items():
                counts[table] += count
    return DumpResult(
        path=target,
        retention=retention,
        filtered_rows=filtered,
        alembic_version=version,
        table_counts=counts,
        database=engine.url.database or "",
        user=engine.url.username or "",
    )


async def dump_database(
    *,
    engine: AsyncEngine,
    target: Path,
    command_factory: DumpCommandFactory,
    attempts: int = DUMP_ATTEMPTS,
    retry_delay_seconds: float = DUMP_RETRY_DELAY_SECONDS,
    as_of: datetime | None = None,
) -> DumpResult:
    """
    Снимает дамп с повторами: обрыв соединения с БД не срывает бэкап.
    """
    as_of = as_of or datetime.now(UTC)
    for attempt in range(1, attempts + 1):
        try:
            result = await _dump_once(engine, target, command_factory, as_of)
        except (DumpError, OSError, sa.exc.DBAPIError) as exc:
            target.unlink(missing_ok=True)
            if attempt == attempts:
                raise DumpError(f"Не удалось снять дамп БД: {exc}") from exc
            logger.warning("backup_dump_retry", attempt=attempt, error=type(exc).__name__)
            await asyncio.sleep(retry_delay_seconds)
            continue
        logger.info("backup_dump_done", tables=len(result.table_counts))
        return result
    raise AssertionError("unreachable")
