"""
API → настоящая очередь Celery → Docker → БД → очистка и освобождение допуска.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from celery import Celery
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.dependencies import get_current_user
from api.tasks import test_runs as api_runs
from db.models.repositories import Repository
from db.models.tasks import TaskRepository
from db.session import get_session
from services.test_profile_types import TestProfile as Profile
from services.test_run_lock import execution_lock
from tests.factories import make_task, make_user
from tests.migration_support import run_alembic

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("TRACKER_TEST_RUN_LIVE") != "1",
        reason="Нужен явный сквозной Docker-прогон",
    ),
    pytest.mark.usefixtures("isolated_disk_roots"),
]
BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def live_subnet() -> str:
    identifiers = subprocess.check_output(["docker", "network", "ls", "-q"], text=True).split()
    networks = json.loads(subprocess.check_output(["docker", "network", "inspect", *identifiers]))
    used = [
        ipaddress.ip_network(entry["Subnet"])
        for network in networks
        for entry in ((network.get("IPAM") or {}).get("Config") or [])
        if entry.get("Subnet")
    ]
    for candidate in ipaddress.ip_network("198.18.0.0/15").subnets(new_prefix=28):
        if not any(candidate.overlaps(existing) for existing in used if existing.version == 4):
            return str(candidate)
    raise RuntimeError("Нет отдельной подсети для сквозного теста")


@dataclass
class LiveRun:
    client: httpx.AsyncClient
    sender: Celery
    queue: str
    environment: dict[str, str]
    task_id: str
    task_code: str
    repository_id: str
    root: Path
    worker: asyncio.subprocess.Process | None = None

    async def start_worker(self) -> None:
        log = open(self.root / "worker.log", "ab")
        self.worker = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.run_stability_worker",
            cwd=BACKEND,
            env=self.environment,
            start_new_session=True,
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
        )
        log.close()
        async with asyncio.timeout(30):
            while True:
                if self.worker.returncode is not None:
                    raise RuntimeError(f"Тестовый воркер завершился: {self.worker.returncode}")
                pong = await asyncio.to_thread(self.sender.control.ping, timeout=0.3)
                if pong:
                    return
                await asyncio.sleep(0.1)

    async def wait(self, run_id: str, *, terminal: bool = True) -> dict[str, Any]:
        async with asyncio.timeout(150):
            while True:
                response = await self.client.get(f"/tasks/{self.task_id}/test-runs/{run_id}")
                assert response.status_code == 200, response.text
                row: dict[str, Any] = response.json()
                if (
                    terminal
                    and row["cleanup_status"] == "done"
                    and row["finished_at"]
                    and row["execution_result"]
                    and row["execution_result"]["phase"] == "done"
                ):
                    # Запись done уже видна, но финализатор ещё может владеть
                    # файловым lock. Следующий запуск ждёт полного выхода.
                    with execution_lock(uuid.UUID(run_id)) as idle:
                        if idle:
                            return row
                if not terminal and row["execution_result"]:
                    return row
                await asyncio.sleep(0.1)

    async def launch(self, check: str, key: str | None = None) -> str:
        response = await self.client.post(
            f"/tasks/{self.task_id}/test-runs",
            json={
                "repository_id": self.repository_id,
                "check": check,
                "idempotency_key": key or str(uuid.uuid4()),
            },
        )
        assert response.status_code == 201, response.text
        identity = response.json()["id"]
        assert isinstance(identity, str)
        return identity


@pytest.fixture
async def live_sessions(scratch_database: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    run_alembic(scratch_database, "upgrade", "head")
    engine = create_async_engine(scratch_database)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def live_run(
    *,
    scratch_database: str,
    redis_container: None,
    live_sessions: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_subnet: str,
) -> AsyncIterator[LiveRun]:
    sessions = live_sessions
    root = tmp_path / "repos"
    root.mkdir(exist_ok=True)
    queue = "stability-" + uuid.uuid4().hex
    redis_url = os.environ["REDIS_URL"].rsplit("/", 1)[0] + "/15"
    sender = Celery(queue, broker=redis_url)
    environment = {
        **os.environ,
        "DATABASE_URL": scratch_database,
        "REDIS_URL": redis_url,
        "TRACKER_REPOS_ROOT": str(root),
        "TRACKER_USER_FILES_ROOT": str(tmp_path / "artifacts"),
        "CLAUDE_SESSIONS_ROOT": str(tmp_path / "sessions"),
        "TRACKER_STABILITY_QUEUE": queue,
        "TRACKER_TEST_POOL_NAME": queue,
        "TRACKER_STABILITY_SUBNET": live_subnet,
    }
    image = os.environ.get("TRACKER_TEST_RUN_IMAGE", "python:3.12-slim")
    commands = {
        key: "python -u -c \"from pathlib import Path; print('RUN-COMMAND'); "
        "Path('report.xml').write_text('<testsuite/>'); " + tail + '"'
        for key, tail in {
            "success": "pass",
            "failure": "raise SystemExit(1)",
            "unknown_exit": "raise SystemExit(3)",
            "diagnostics_timeout": "pass",
            "cancel": "import time; time.sleep(60)",
            "timeout": "import time; time.sleep(60)",
            "report_error": "pass",
            "metrics_error": "pass",
            "cleanup_delay": "pass",
            "worker_lost": "pass",
        }.items()
    }
    async with sessions() as db:
        user = await make_user(db)
        task = await make_task(db, created_by=user.id)
        repository = Repository(
            name="checks",
            git_url="https://example.com/checks.git",
            test_profile=Profile(
                commands=commands,
                shared_services=False,
                timeout_seconds=10,
                preparation_timeout_seconds=120,
                finalization_timeout_seconds=120,
                report_paths=["report.xml"],
                failure_exit_codes={name: [1] for name in commands},
            ).model_dump(),
        )
        db.add(repository)
        await db.flush()
        db.add(
            TaskRepository(
                task_id=task.id,
                repository_id=repository.id,
                branch_name="checks",
                base_branch="main",
                role="read_write",
            )
        )
        await db.commit()
    source = root / task.code / repository.name
    (source / ".git").mkdir(parents=True)
    (source / "compose.yml").write_text(
        json.dumps(
            {
                "services": {
                    "app": {
                        "image": image,
                        "entrypoint": [],
                        "working_dir": "/app",
                        "volumes": [".:/app"],
                    }
                }
            }
        )
    )
    cache = root / ".test-build-cache" / "keep"
    cache.parent.mkdir()
    cache.write_text("preserve")
    app = FastAPI()
    app.include_router(api_runs.router)

    async def session() -> AsyncIterator[Any]:
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user] = lambda: user

    def send(run_id: str) -> None:
        sender.send_task("execute_test_run", args=[run_id], queue=queue)

    monkeypatch.setattr("tasks.test_runs.execute_test_run", SimpleNamespace(delay=send))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        case = LiveRun(
            client=client,
            sender=sender,
            queue=queue,
            environment=environment,
            task_id=str(task.id),
            task_code=task.code,
            repository_id=str(repository.id),
            root=root,
        )
        try:
            await case.start_worker()
            yield case
            assert cache.read_text() == "preserve"
        finally:
            # Удаляем исключительно контейнеры прогонов этого временного репозитория.
            listing = await client.get(f"/tasks/{case.task_id}/test-runs")
            for run in listing.json():
                process = await asyncio.create_subprocess_exec(
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=tracker.test_run={run['id']}",
                    stdout=asyncio.subprocess.PIPE,
                )
                output, _ = await process.communicate()
                if output.strip():
                    removing = await asyncio.create_subprocess_exec(
                        "docker",
                        "rm",
                        "-f",
                        "-v",
                        *output.decode().split(),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await removing.wait()
            if case.worker and case.worker.returncode is None:
                case.worker.terminate()
                try:
                    await asyncio.wait_for(case.worker.wait(), 15)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(case.worker.pid, signal.SIGKILL)
                    await case.worker.wait()
            sender.close()


class TestLiveTestRuns:
    async def test_full_local_without_test_only(
        self, live_run: LiveRun, live_sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        async with live_sessions() as db:
            repository = await db.get(Repository, uuid.UUID(live_run.repository_id))
            assert repository is not None
            profile = dict(repository.test_profile or {})
            profile["full_runner"] = "local"
            profile["commands"] = {
                **profile["commands"],
                "unit": "printf FULL-UNIT",
                "lint": "printf FULL-LINT",
            }
            repository.test_profile = profile
            await db.commit()
        response = await live_run.client.post(
            f"/tasks/{live_run.task_id}/test-runs",
            json={
                "repository_id": live_run.repository_id,
                "scope": "full",
                "check": "unit_lint",
            },
        )
        assert response.status_code == 201, response.text
        row = await live_run.wait(response.json()["id"])
        assert row["provider"] == "tracker" and row["status"] == "passed", row
        assert "FULL-UNIT" in row["logs"] and "FULL-LINT" in row["logs"]
        assert row["cleanup_status"] == "done"
        assert "TEST_ONLY" in row["remote"]["fallback_reason"]

    @pytest.mark.parametrize(
        "check,expected",
        [
            ("success", "passed"),
            ("failure", "failed"),
            ("unknown_exit", "check_error"),
            ("diagnostics_timeout", "passed"),
            ("timeout", "timed_out"),
            ("report_error", "passed"),
            ("metrics_error", "passed"),
            ("cleanup_delay", "passed"),
        ],
    )
    async def test_complete_cycle(self, live_run: LiveRun, check: str, expected: str) -> None:
        key = str(uuid.uuid4())
        identity = await live_run.launch(check, key)
        if check != "diagnostics_timeout":
            assert await live_run.launch(check, key) == identity
        row = await live_run.wait(identity)
        if check == "diagnostics_timeout":
            assert await live_run.launch(check, key) == identity
        assert row["status"] == expected, (
            f"{row.get('error') or 'статус не совпал'}; последние логи: "
            f"{str(row.get('logs') or '')[-2000:]}"
        )
        assert row["execution_result"]["phase"] == "done"
        assert row["logs"].count("RUN-COMMAND") == 1
        assert len(row["report_files"]) == 1
        report = live_run.root.parent / "artifacts" / live_run.task_code / row["report_files"][0]
        assert report.read_text() == "<testsuite/>"
        tickets = live_run.root / ("." + live_run.queue) / "tickets.json"
        assert identity not in json.loads(tickets.read_text())
        # После освобождения допуска следующий короткий прогон действительно стартует.
        follow = await live_run.wait(await live_run.launch("success"))
        assert follow["status"] == "passed"

    async def test_container_environment(
        self,
        live_run: LiveRun,
        live_sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        source = live_run.root / live_run.task_code / "checks"
        tools = source / "probe-bin"
        tools.mkdir()
        probe = tools / "tracker-env-probe"
        probe.write_text(
            "#!/bin/sh\nset -eu\n"
            '[ "$TRACKER_ENV_PROBE" = "preserved" ]\n'
            '[ "$PWD" = "/app" ]\n'
            'printf "%s\\n" "IMAGE-PATH-PRESERVED"\n'
            'printf "<testsuite/>" > report.xml\n'
        )
        probe.chmod(0o755)
        manifest_path = source / "compose.yml"
        manifest = json.loads(manifest_path.read_text())
        manifest["services"]["app"]["environment"] = {
            "PATH": "/app/probe-bin:/usr/local/bin:/usr/bin:/bin",
            "TRACKER_ENV_PROBE": "preserved",
        }
        manifest_path.write_text(json.dumps(manifest))
        async with live_sessions() as db:
            repository = await db.get(Repository, uuid.UUID(live_run.repository_id))
            assert repository is not None
            profile = Profile.model_validate(repository.test_profile)
            profile.commands["environment"] = "tracker-env-probe"
            repository.test_profile = profile.model_dump()
            await db.commit()

        row = await live_run.wait(await live_run.launch("environment"))
        assert row["status"] == "passed", row
        assert row["exit_code"] == 0
        assert "IMAGE-PATH-PRESERVED" in row["logs"]
        assert row["cleanup_status"] == "done"
        assert len(row["report_files"]) == 1

    async def test_stop_running_and_queued(self, live_run: LiveRun) -> None:
        active = await live_run.launch("cancel")
        async with asyncio.timeout(90):
            while True:
                row = (
                    await live_run.client.get(f"/tasks/{live_run.task_id}/test-runs/{active}")
                ).json()
                if "RUN-COMMAND" in row["logs"]:
                    break
                await asyncio.sleep(0.1)
        queued = await live_run.launch("success")
        for identity in (queued, active):
            response = await live_run.client.post(
                f"/tasks/{live_run.task_id}/test-runs/{identity}/stop"
            )
            assert response.json()["cancel_requested"]
        for identity in (active, queued):
            row = await live_run.wait(identity)
            assert row["status"] == "cancelled"
        assert "RUN-COMMAND" not in row["logs"]

    async def test_worker_loss_after_result(self, live_run: LiveRun) -> None:
        key = str(uuid.uuid4())
        identity = await live_run.launch("worker_lost", key)
        row = await live_run.wait(identity, terminal=False)
        assert row["execution_result"]["status"] == "passed"
        assert live_run.worker is not None
        await asyncio.wait_for(live_run.worker.wait(), 15)
        await live_run.start_worker()
        assert await live_run.launch("worker_lost", key) == identity
        row = await live_run.wait(identity)
        assert row["status"] == "passed" and row["logs"].count("RUN-COMMAND") == 1
