"""
Общий архив журналов GitLab: потоковая загрузка, сокрытие секретов и пагинация.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import uuid
from collections.abc import Iterator
from contextlib import aclosing, closing
from typing import Any, BinaryIO

from sqlalchemy.ext.asyncio import AsyncSession

from clients.gitlab import TEST_STREAM_CHUNK_BYTES, GitlabClient
from db.models.repositories import Repository
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services.ci_log_files import LogWriter, log_relative, open_log, remove_log, replace_log
from services.errors import ConflictError, ExternalServiceError, NotFoundError, ValidationError
from services.gitlab_test_contract import TERMINAL_JOB_STATUSES, RemoteCheck, RemoteJob
from services.gitlab_test_runs import test_client
from services.test_run_lock import execution_lock
from services.test_run_output import log_page, log_page_bounds

MAX_PAGE_JOBS = 10
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
ARCHIVE_TIMEOUT_SECONDS = 60


def archive_id(run: TestRun, jobs: list[RemoteJob], *, headers: bool) -> uuid.UUID:
    scope = [job.id for job in jobs]
    terminal = all(job.status in TERMINAL_JOB_STATUSES for job in jobs)
    return uuid.uuid5(
        run.id,
        json.dumps(
            [run.remote.get("pipeline_id") if run.remote else None, headers, scope, terminal]
        ),
    )


def selected_jobs(remote: RemoteCheck, job_id: int | None = None) -> list[RemoteJob]:
    jobs = list({job.id: job for job in [*remote.preparation_jobs, *remote.jobs]}.values())
    if job_id is not None:
        jobs = [job for job in jobs if job.id == job_id]
        if not jobs:
            raise NotFoundError("Job не принадлежит проверке")
    if len(jobs) > MAX_PAGE_JOBS:
        raise ValidationError("Более 10 журналов: скачайте нужную job во вкладке Тесты")
    return jobs


def archive_exists(task_code: str, identifier: uuid.UUID) -> bool:
    try:
        with open_log(task_code, identifier):
            return True
    except FileNotFoundError:
        return False


async def ensure_archive(
    db: AsyncSession,
    run: TestRun,
    jobs: list[RemoteJob],
    *,
    refresh: bool,
    headers: bool,
) -> tuple[str, uuid.UUID]:
    task = await db.get(Task, run.task_id)
    if task is None:
        raise NotFoundError("Задача не найдена")
    identifier = archive_id(run, jobs, headers=headers)
    with execution_lock(identifier) as owned:
        if not owned:
            raise ConflictError("Журнал загружается; повторите чтение")
        terminal = all(job.status in TERMINAL_JOB_STATUSES for job in jobs)
        if (terminal or not refresh) and archive_exists(task.code, identifier):
            await db.commit()
            return task.code, identifier
        repository = await db.get(Repository, run.repository_id)
        if repository is None:
            raise NotFoundError("Репозиторий не найден")
        remote = RemoteCheck.model_validate(run.remote or {})
        await db.commit()
        temporary = uuid.uuid4()
        try:
            async with (
                asyncio.timeout(ARCHIVE_TIMEOUT_SECONDS),
                test_client(repository, remote) as client,
            ):
                actual = await client.test_jobs(remote.project_id, remote.pipeline_id or 0)
                if {job.id for job in jobs} - {job["id"] for job in actual}:
                    raise NotFoundError("Job не найдена в pipeline")
                with closing(
                    LogWriter(
                        task.code,
                        temporary,
                        client.log_environment(run.profile.get("environment", {})),
                    )
                ) as writer:
                    await write_archive(
                        client=client, remote=remote, jobs=jobs, writer=writer, headers=headers
                    )
            replace_log(task.code, temporary, identifier)
        except TimeoutError as exc:
            raise ExternalServiceError(
                "Истёк срок чтения журналов GitLab", is_transient=True
            ) from exc
        except OSError as exc:
            raise ValidationError("Не удалось сохранить журнал GitLab") from exc
        finally:
            try:
                remove_log(task.code, temporary)
            except FileNotFoundError:
                pass
    return task.code, identifier


async def write_archive(
    *,
    client: GitlabClient,
    remote: RemoteCheck,
    jobs: list[RemoteJob],
    writer: LogWriter,
    headers: bool,
) -> None:
    total = 0
    for job in jobs:
        if headers:
            writer.write(f"--- {job.name} ({job.id}) ---\n")
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        async with aclosing(client.iter_test_trace(remote.project_id, job.id)) as chunks:
            async for chunk in chunks:
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise ValidationError("Журнал превышает предел архива 64 МиБ")
                writer.write(decoder.decode(chunk))
                if writer.file.tell() > MAX_ARCHIVE_BYTES:
                    raise ValidationError("Журнал превышает предел архива 64 МиБ")
        writer.write(decoder.decode(b"", final=True))
        if headers:
            writer.write("\n")
    writer.write("", final=True)
    if writer.file.tell() > MAX_ARCHIVE_BYTES:
        raise ValidationError("Журнал превышает предел архива 64 МиБ")


async def remote_log_page(
    db: AsyncSession,
    run: TestRun,
    *,
    offset: str,
    limit: str,
    version: str,
) -> dict[str, Any]:
    remote = RemoteCheck.model_validate(run.remote or {})
    jobs = selected_jobs(remote)
    view = TestRun(id=run.id, profile=run.profile, logs="", log_artifact=None)
    log_page_bounds(offset, limit)
    if not jobs:
        return {**log_page(view, offset=offset, limit=limit, version=version), "source": "gitlab"}
    task_code, identifier = await ensure_archive(db, run, jobs, refresh=not version, headers=True)
    view.id = identifier
    view.attempts = []
    view.log_artifact = log_relative(identifier)
    page = log_page(view, offset=offset, limit=limit, version=version, task_code=task_code)
    page.update(
        id=str(run.id),
        source="gitlab",
        log_complete=all(job.status in TERMINAL_JOB_STATUSES for job in jobs),
    )
    return page


async def open_remote_log(db: AsyncSession, run: TestRun, job_id: int) -> BinaryIO:
    remote = RemoteCheck.model_validate(run.remote or {})
    task_code, identifier = await ensure_archive(
        db, run, selected_jobs(remote, job_id), refresh=True, headers=False
    )
    return open_log(task_code, identifier)


def log_chunks(file: BinaryIO) -> Iterator[bytes]:
    try:
        while chunk := file.read(TEST_STREAM_CHUNK_BYTES):
            yield chunk
    finally:
        file.close()
