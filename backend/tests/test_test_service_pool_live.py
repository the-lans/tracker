"""Настоящие Docker/SQL/Redis: запускать с TRACKER_TEST_POOL_LIVE=1.

Собственный случайный пул, без опубликованных портов. Все ресурсы удаляются
в finally даже при провале проверки. Продовые контейнеры не используются.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import subprocess
import uuid
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from db.base import Base
from db.models.enums import RepositoryRole
from db.models.repositories import Repository
from db.models.tasks import TaskRepository
from db.models.test_runs import TestRun as Run
from services import session_test_environment as env
from services import test_admission as admission
from services import test_build_cache as cache
from services import test_memory_history, test_runs
from services import test_service_pool as pool
from services.session_test_environment_worker import run_environment_operation
from services.test_profile_types import TestExecutionProfile as ExecutionProfile
from tests.factories import make_task

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("TRACKER_TEST_POOL_LIVE") != "1", reason="Нужен явный запуск Docker-проверки"
    ),
    pytest.mark.usefixtures("isolated_disk_roots"),
]


async def docker(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    async with asyncio.timeout(180):
        output, error = await process.communicate()
    if process.returncode:
        # В SQL/ACL могут быть временные пароли; аргументы и сырой stderr не выводим.

        detail = re.sub(r"[a-f0-9]{24,}", "[секрет]", error.decode())
        raise RuntimeError(f"Docker {args[0]}: {detail[:600]}")
    return output.decode().strip()


@pytest.fixture(autouse=True)
def reserve_live_subnets(monkeypatch: pytest.MonkeyPatch) -> None:
    identifiers = subprocess.check_output(["docker", "network", "ls", "-q"], text=True).split()
    networks = json.loads(subprocess.check_output(["docker", "network", "inspect", *identifiers]))
    used = [
        ipaddress.ip_network(entry["Subnet"])
        for network in networks
        for entry in ((network.get("IPAM") or {}).get("Config") or [])
        if entry.get("Subnet")
    ]
    reserved: list[ipaddress.IPv4Network] = []
    original_docker = docker
    original_command = test_runs.docker_command
    original_environment_docker = env.docker
    original_isolated_config = test_runs.isolated_config

    def next_subnet() -> ipaddress.IPv4Network:
        subnet = next(
            (
                candidate
                for candidate in ipaddress.ip_network("198.18.0.0/15").subnets(new_prefix=28)
                if isinstance(candidate, ipaddress.IPv4Network)
                if not any(
                    candidate.overlaps(existing)
                    for existing in (*used, *reserved)
                    if existing.version == 4
                )
            ),
            None,
        )
        if subnet is None:
            raise RuntimeError("Нет отдельной подсети для live pool теста")
        reserved.append(subnet)
        return subnet

    async def run(*args: str) -> str:
        if args[:2] == ("network", "create"):
            subnet = next_subnet()
            args = (*args[:2], "--subnet", str(subnet), *args[2:])
        return await original_docker(*args)

    async def isolated_config(*args: Any, **kwargs: Any) -> dict[str, Any]:
        config = await original_isolated_config(*args, **kwargs)
        for network in config["networks"].values():
            network["ipam"] = {"config": [{"subnet": str(next_subnet())}]}
            network["internal"] = True
        return config

    async def command(*args: str) -> str:
        if args[:2] == ("network", "create"):
            args = (*args[:2], "--subnet", str(next_subnet()), *args[2:])
        return await original_command(*args)

    def environment_docker(*args: str, required: bool = True) -> str:
        if args[:2] == ("network", "create"):
            args = (*args[:2], "--subnet", str(next_subnet()), *args[2:])
        return original_environment_docker(*args, required=required)

    monkeypatch.setitem(globals(), "docker", run)
    monkeypatch.setattr(test_runs, "docker_command", command)
    monkeypatch.setattr(env, "docker", environment_docker)
    monkeypatch.setattr(test_runs, "isolated_config", isolated_config)


@pytest.fixture
def deliver_check(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[uuid.UUID, async_sessionmaker[AsyncSession]], Coroutine[Any, Any, None]]:
    """Повторная доставка ожидающих прогонов без внешнего Celery-потребителя."""
    from tasks.test_runs import execute_test_run

    monkeypatch.setattr(execute_test_run, "apply_async", Mock())

    async def deliver(run_id: uuid.UUID, factory: async_sessionmaker[AsyncSession]) -> None:
        async with asyncio.timeout(180):
            while True:
                await test_runs.execute_run(run_id)
                async with factory() as db:
                    run = await db.get(Run, run_id)
                    if run is None or run.status not in test_runs.ACTIVE_STATUSES:
                        return
                await asyncio.sleep(5)

    return deliver


class TestLivePool:
    async def test_parallel_isolation(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setenv("TRACKER_TEST_POOL_NAME", "tracker-pool-live-" + uuid.uuid4().hex[:12])
        name = pool.pool_name()
        runs = [uuid.uuid4() for _ in range(3)]
        values = []
        try:
            values = list(
                await asyncio.gather(
                    *(
                        pool.provision(
                            docker,
                            run,
                            slot,
                            ["postgres", "mysql", "redis"],
                            django_workers=2,
                        )
                        for slot, run in enumerate(runs)
                    )
                )
            )

            # Три одновременных приложения с одинаковыми именами таблиц и ключей.
            async def exercise(index: int) -> None:
                env = values[index]
                db = env["POSTGRES_DB"]
                await docker(
                    "exec",
                    "-e",
                    "PGPASSWORD=" + env["POSTGRES_PASSWORD"],
                    name + "-postgres",
                    "psql",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    env["POSTGRES_USER"],
                    "-d",
                    db,
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-tAc",
                    f"CREATE TABLE sample (n int); INSERT INTO sample VALUES ({index})",
                )
                await docker(
                    "exec",
                    "-e",
                    "MYSQL_PWD=" + env["MYSQL_DB_PASSWORD"],
                    name + "-mysql",
                    "mysql",
                    "-h127.0.0.1",
                    "-u" + env["MYSQL_DB_USER"],
                    db,
                    "-e",
                    f"CREATE TABLE sample (n int); INSERT INTO sample VALUES ({index})",
                )
                await pool.redis(docker, "SET", "same-key", str(index), db=1, slot=index)
                await pool.redis(docker, "SET", db + "_same-key", str(index), slot=index)

            await asyncio.gather(*(exercise(i) for i in range(3)))
            # Старые CPU-квоты снимаются без смены контейнера и потери данных.
            before = await docker("inspect", "--format", "{{.Id}}", name + "-mysql")
            await docker("update", "--cpus=0.125", name + "-mysql")
            await pool.ensure_persistent_services(docker)
            assert await docker("inspect", "--format", "{{.Id}}", name + "-mysql") == before
            for role in ("postgres", "mysql", "redis-0", "redis-1", "redis-2"):
                maximum = await docker("exec", name + "-" + role, "cat", "/sys/fs/cgroup/cpu.max")
                assert maximum.startswith("max ")
            for run in runs:
                assert len(pool.read_json(pool.lease_path(run))["databases"]) == 5
            # PostgreSQL не даёт роли первого прогона подключиться к базе второго.
            with pytest.raises(RuntimeError):
                await docker(
                    "exec",
                    "-e",
                    "PGPASSWORD=" + values[0]["POSTGRES_PASSWORD"],
                    name + "-postgres",
                    "psql",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    values[0]["POSTGRES_USER"],
                    "-d",
                    values[1]["POSTGRES_DB"],
                    "-c",
                    "SELECT 1",
                )
            with pytest.raises(RuntimeError):
                await docker(
                    "exec",
                    "-e",
                    "MYSQL_PWD=" + values[0]["MYSQL_DB_PASSWORD"],
                    name + "-mysql",
                    "mysql",
                    "-h127.0.0.1",
                    "-u" + values[0]["MYSQL_DB_USER"],
                    values[1]["MYSQL_DB_NAME"],
                    "-e",
                    "SELECT 1",
                )
            # Запрещены глобальные очистки и через named user, и через password-only AUTH.
            for user in ("runner", "default"):
                for command in ("CONFIG", "ACL", "SHUTDOWN"):
                    arguments = [
                        "exec",
                        "-e",
                        "REDISCLI_AUTH=" + values[0]["REDIS_PASSWORD"],
                        name + "-redis-0",
                        "redis-cli",
                        "--no-auth-warning",
                        "-e",
                        "--user",
                        user,
                    ]
                    arguments += (
                        [command, "GET", "*"]
                        if command == "CONFIG"
                        else [command, "LIST"]
                        if command == "ACL"
                        else [command]
                    )
                    with pytest.raises(RuntimeError):
                        await docker(*arguments)
            # Пароль первого прогона не даёт удалить данные в экземпляре второго.
            with pytest.raises(RuntimeError):
                await docker(
                    "exec",
                    "-e",
                    "REDISCLI_AUTH=" + values[0]["REDIS_PASSWORD"],
                    name + "-redis-1",
                    "redis-cli",
                    "--no-auth-warning",
                    "-e",
                    "--user",
                    "runner",
                    "-n",
                    "1",
                    "DEL",
                    "same-key",
                )
            await pool.redis(docker, "SET", "line\nbreak", "alive", slot=0)
            # Сбой очистки не теряет журнал; следующий исполнитель может продолжить.
            original_sql = pool.sql

            async def fail_once(*args: object) -> str:
                raise RuntimeError("Искусственный временный сбой SQL")

            with monkeypatch.context() as patch:
                patch.setattr(pool, "sql", fail_once)
                with pytest.raises(RuntimeError):
                    await pool.cleanup(docker, runs[0])
            assert pool.sql is original_sql
            assert pool.lease_path(runs[0]).exists()
            await pool.cleanup(docker, runs[0])
            await pool.cleanup(docker, runs[0])
            # Повтор того же прогона/слота получает чистые базы, даже с теми же именами.
            values[0] = await pool.provision(docker, runs[0], 0, ["postgres", "mysql", "redis"])
            fresh_db = values[0]["POSTGRES_DB"]
            assert (
                await docker(
                    "exec",
                    name + "-postgres",
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    fresh_db,
                    "-tAc",
                    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'",
                )
                == "0"
            )
            assert (
                await pool.sql(
                    docker,
                    "mysql",
                    "SELECT count(*) FROM information_schema.tables "
                    f"WHERE TABLE_SCHEMA='{fresh_db}'",
                )
                == "0"
            )
            assert await pool.redis(docker, "DBSIZE", db=1) == "0"
            assert await pool.redis(docker, "GET", fresh_db + "_same-key") == ""
            await exercise(0)
            await pool.cleanup(docker, runs[0])
            for index in (1, 2):
                db = values[index]["POSTGRES_DB"]
                result = await docker(
                    "exec",
                    name + "-postgres",
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    db,
                    "-tAc",
                    "SELECT n FROM sample",
                )
                assert result == str(index)
                assert await pool.sql(docker, "mysql", f"SELECT n FROM `{db}`.sample") == str(index)
                assert await pool.redis(docker, "GET", "same-key", db=1, slot=index) == str(index)
                assert await pool.redis(docker, "GET", db + "_same-key", slot=index) == str(index)
            await pool.cleanup(docker, runs[1])
            await pool.cleanup(docker, runs[2])
            assert not list(pool.root().glob("run-*.json"))
            assert (
                await pool.sql(
                    docker,
                    "postgres",
                    "SELECT datname FROM pg_database "
                    "WHERE datname LIKE 'r%' OR datname LIKE 'test_r%'",
                )
                == ""
            )
            assert (
                await pool.sql(
                    docker,
                    "mysql",
                    "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                    "WHERE SCHEMA_NAME LIKE 'r%' OR SCHEMA_NAME LIKE 'test_r%'",
                )
                == ""
            )
            for slot in range(3):
                for index in range(16):
                    assert await pool.redis(docker, "DBSIZE", db=index, slot=slot) == "0"
            # Все три прогона использовали ровно три постоянных сервисных контейнера.
            ids = (await docker("ps", "-q", "--filter", f"label={pool.LABEL}={name}")).split()
            assert len(ids) == 5
        finally:
            # Удаляем только случайное имя собственного пула. Без глобального prune.
            ids = (await docker("ps", "-aq", "--filter", f"label={pool.LABEL}={name}")).split()
            if ids:
                await docker("rm", "-f", "-v", *ids)
            for kind in ("network", "volume"):
                names = (
                    await docker(kind, "ls", "-q", "--filter", f"label={pool.LABEL}={name}")
                ).split()
                if names:
                    await docker(kind, "rm", *names)
            assert not (await docker("ps", "-aq", "--filter", f"label={pool.LABEL}={name}"))

    async def test_executor_lifecycle(
        self,
        scratch_database: str,
        redis_container: None,
        deliver_check: Callable[
            [uuid.UUID, async_sessionmaker[AsyncSession]], Coroutine[Any, Any, None]
        ],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Весь путь Tracker: queued -> prepare -> app -> passed -> cleanup=done."""

        engine = create_async_engine(scratch_database)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        monkeypatch.setattr(test_runs, "async_session_factory", factory)
        monkeypatch.setattr(admission, "async_session_factory", factory)
        monkeypatch.setattr(test_memory_history, "async_session_factory", factory)
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        monkeypatch.setenv("TRACKER_TEST_POOL_NAME", "tracker-pool-exec-" + uuid.uuid4().hex[:12])
        name = pool.pool_name()
        commands = (
            'export PGPASSWORD="$POSTGRES_PASSWORD"; '
            'psql -h "$POSTGRES_HOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" '
            '-v ON_ERROR_STOP=1 -c "CREATE TABLE sample (n int);"; '
            "while [ ! -f /workspace/repository/.release-test ]; do sleep 0.2; done"
        )
        try:
            # На рабочем сервере пул прогревается до приёма очереди tests.
            await pool.ensure_services(docker, ["postgres"])
            async with factory() as db:
                task = await make_task(db)
                repo = Repository(name="pool-smoke", git_url="https://example.invalid/smoke.git")
                db.add(repo)
                await db.flush()
                db.add(
                    TaskRepository(
                        task_id=task.id,
                        repository_id=repo.id,
                        role=RepositoryRole.READ_WRITE,
                        branch_name="smoke",
                        base_branch="main",
                    )
                )
                await db.commit()
                source = tmp_path / "repos" / task.code / repo.name
                (source / ".git").mkdir(parents=True)
                (source / "README.md").write_text("Временный репозиторий проверки исполнителя")
                profile = ExecutionProfile(
                    runner_image="postgres:16-alpine",
                    services=["postgres"],
                    commands={"integration": commands},
                    start_dependencies={"integration": True},
                    timeout_seconds=120,
                    memory_reservation_mb=128,
                )
                ids = []
                for _ in range(3):
                    run = await test_runs.create_run(
                        db=db,
                        task=task,
                        repository_id=repo.id,
                        check="integration",
                        source="manual",
                        idempotency_key=uuid.uuid4(),
                        profile_snapshot=profile.model_dump(),
                    )
                    ids.append(run.id)
            execution = asyncio.gather(*(deliver_check(run_id, factory) for run_id in ids))
            overlapped = False
            for _ in range(300):
                names = (await docker("ps", "--format", "{{.Names}}")).split()
                if all(f"tracker-check-{run_id.hex}-run" in names for run_id in ids):
                    overlapped = True
                    for run_id in ids:
                        # Все три реально запущены: отпускаем их явным барьером,
                        # а не надеемся на фиксированную длительность pg_sleep.
                        (test_runs.run_directory(task, run_id) / "source" / ".release-test").touch()
                        info = json.loads(
                            await docker("inspect", f"tracker-check-{run_id.hex}-run")
                        )[0]
                        assert info["HostConfig"]["Memory"] == 0
                        assert info["HostConfig"]["MemorySwap"] == 0
                    break
                if execution.done():
                    break
                await asyncio.sleep(0.2)
            await execution
            async with factory() as db:
                rows = list((await db.scalars(sa.select(Run))).all())
            if not overlapped:
                details = [
                    {
                        "status": row.status,
                        "error": row.error,
                        "logs": str(row.logs or "")[-2000:],
                    }
                    for row in rows
                ]
                pytest.fail(f"Три контейнера не перекрылись; результаты: {details}")
            assert overlapped, "Три контейнера должны реально работать одновременно"
            async with factory() as db:
                rows = list((await db.scalars(sa.select(Run))).all())
                assert len(rows) == 3
                for row in rows:
                    assert (
                        row.resource_usage
                        and row.resource_usage["diagnosis"]["category"] == "passed"
                    )
                    assert row.resource_usage["system_memory"]["combined_peak_bytes"] > 0
                assert all(row.status == "passed" for row in rows), [
                    (row.status, row.error) for row in rows
                ]
                (tmp_path / "executor-metrics.json").write_text(
                    json.dumps(
                        [
                            {
                                "id": str(row.id),
                                "status": row.status,
                                "cleanup": row.cleanup_status,
                                "started_at": str(row.started_at),
                                "finished_at": str(row.finished_at),
                                "resources": row.resource_usage,
                            }
                            for row in rows
                        ],
                        ensure_ascii=False,
                    )
                )
                assert all(row.cleanup_status == "done" for row in rows), [
                    (row.cleanup_status, row.cleanup_error) for row in rows
                ]
                assert len({row.profile["environment"]["POSTGRES_DB"] for row in rows}) == 3
            # Отрицательные исходы тоже обязаны завершиться подтверждённой очисткой.
            for expected in ("failed", "cancelled", "timed_out"):
                negative = profile.model_copy(deep=True)
                negative.commands = {
                    "integration": "exit 1" if expected == "failed" else "sleep 30"
                }
                negative.failure_exit_codes = {"integration": [1]}
                negative.timeout_seconds = 10
                async with factory() as db:
                    run = await test_runs.create_run(
                        db=db,
                        task=task,
                        repository_id=repo.id,
                        check="integration",
                        source="manual",
                        idempotency_key=uuid.uuid4(),
                        profile_snapshot=negative.model_dump(),
                    )
                    ids.append(run.id)
                process = asyncio.create_task(deliver_check(run.id, factory))
                if expected == "cancelled":
                    for _ in range(100):
                        names = (await docker("ps", "--format", "{{.Names}}")).split()
                        if f"tracker-check-{run.id.hex}-run" in names:
                            break
                        await asyncio.sleep(0.1)
                    await test_runs.update_run(run.id, cancel_requested=True)
                await process
                async with factory() as db:
                    result = await db.get(Run, run.id)
                    assert result is not None
                    assert result.status == expected, (result.status, result.error)
                    assert result.resource_usage
                    expected_category = {
                        "failed": "test_failure",
                        "cancelled": "cancelled",
                        "timed_out": "timeout",
                    }[expected]
                    assert result.resource_usage["diagnosis"]["category"] == expected_category
                    assert result.cleanup_status == "done", result.cleanup_error
            assert not list(pool.root().glob("run-*.json"))
            assert pool.read_json(pool.root() / "tickets.json") == {}
            assert (
                await pool.sql(
                    docker,
                    "postgres",
                    "SELECT datname FROM pg_database "
                    "WHERE datname LIKE 'r%' OR datname LIKE 'test_r%'",
                )
            ) == ""
        finally:
            # В случае падения ассерта останавливаем только приложения этой проверки.
            for run_id in locals().get("ids", []):
                containers = (
                    await docker("ps", "-aq", "--filter", f"label=tracker.test_run={run_id}")
                ).split()
                if containers:
                    await docker("rm", "-f", "-v", *containers)
                networks = (
                    await docker(
                        "network",
                        "ls",
                        "-q",
                        "--filter",
                        f"label=com.docker.compose.project=tracker-check-{run_id.hex}",
                    )
                ).split()
                if networks:
                    await docker("network", "rm", *networks)
            ids_pool = (await docker("ps", "-aq", "--filter", f"label={pool.LABEL}={name}")).split()
            if ids_pool:
                await docker("rm", "-f", "-v", *ids_pool)
            for kind in ("network", "volume"):
                names = (
                    await docker(kind, "ls", "-q", "--filter", f"label={pool.LABEL}={name}")
                ).split()
                if names:
                    await docker(kind, "rm", *names)
            await engine.dispose()

    async def test_builder_cache(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Второй BuildKit читает слои первого; изменение файла обновляет образ."""

        monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
        prefix = "tracker-pool-cache-" + uuid.uuid4().hex[:12]
        image = prefix + ":test"
        source = tmp_path / "source"
        source.mkdir()
        (source / "Dockerfile").write_text(
            f"FROM scratch\nLABEL tracker.pool_cache_test={prefix}\nCOPY payload /payload\n"
        )
        (source / "payload").write_text("Первая версия")
        manifest = tmp_path / "compose.json"
        run = Run(task_id=uuid.uuid4(), repository_id=uuid.uuid4())
        builders = []
        try:
            identifiers = []
            logs = []
            for attempt in range(3):
                if attempt == 2:
                    (source / "payload").write_text("Вторая версия")
                builder = prefix + "-" + str(attempt)
                builders.append(builder)
                await docker(
                    "buildx",
                    "create",
                    "--name",
                    builder,
                    "--driver",
                    "docker-container",
                    "--driver-opt",
                    "memory=512m,memory-swap=512m,restart-policy=no",
                )
                manifest.write_text(
                    json.dumps({"services": {"app": {"build": {"context": str(source)}}}})
                )
                with cache.build_cache(run=run, manifest=manifest):
                    build = json.loads(manifest.read_text())["services"]["app"]["build"]
                    command = [
                        "docker",
                        "buildx",
                        "build",
                        "--builder",
                        builder,
                        "--load",
                        "--tag",
                        image,
                        "--progress",
                        "plain",
                    ]
                    for key in ("cache_from", "cache_to"):
                        for entry in build.get(key, []):
                            command += ["--" + key.replace("_", "-"), entry]
                    command.append(str(source))
                    process = await asyncio.create_subprocess_exec(
                        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                    )
                    async with asyncio.timeout(180):
                        out, err = await process.communicate()
                    assert process.returncode == 0, (out + err).decode()[-2000:]
                    logs.append((out + err).decode())
                # Каждый экспорт — новое поколение: старые blobs не накапливаются.

                cache_path = Path(build["cache_to"][0].split("dest=", 1)[1].split(",", 1)[0])
                cache_path = cache_path.with_name(cache_path.name.split(".")[0])
                blobs = {entry.name for entry in (cache_path / "blobs/sha256").iterdir()}
                pending = re.findall(
                    r"sha256:([a-f0-9]{64})", (cache_path / "index.json").read_text()
                )
                reached = set()
                while pending:
                    digest = pending.pop()
                    if digest in reached:
                        continue
                    reached.add(digest)
                    try:
                        pending += re.findall(
                            r"sha256:([a-f0-9]{64})",
                            (cache_path / "blobs/sha256" / digest).read_text(),
                        )
                    except (UnicodeError, FileNotFoundError):
                        pass  # uncompressed digest из cache-config не является отдельным blob
                assert not (blobs - reached)
                identifiers.append(await docker("image", "inspect", "--format", "{{.Id}}", image))
                await docker("buildx", "rm", "--force", builder)
                builders.remove(builder)
            assert identifiers[0] == identifiers[1]
            assert identifiers[1] != identifiers[2]
            assert "CACHED" in logs[1]
            assert "importing cache manifest" in logs[1]
        finally:
            for builder in builders:
                await docker("buildx", "rm", "--force", builder)
            if (await docker("image", "ls", "-q", "--filter", f"reference={image}")).strip():
                await docker("image", "rm", image)
            leftover = (
                await docker(
                    "image", "ls", "-aq", "--filter", f"label=tracker.pool_cache_test={prefix}"
                )
            ).split()
            if leftover:
                await docker("image", "rm", *set(leftover))

    async def test_manual_lifecycle(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        task_id = uuid.uuid4()
        name = env.network_name(task_id)
        try:
            result = await run_environment_operation(task_id, "redis")
            assert result.get("status") != "waiting_resources"
            assert (
                pool.read_json(pool.root() / "tickets.json")[str(task_id)]["kind"] == "environment"
            )
            await run_environment_operation(task_id)
            assert str(task_id) not in pool.read_json(pool.root() / "tickets.json")
            assert not (await docker("ps", "-aq", "--filter", f"name=^{name}-redis$"))
        finally:
            await asyncio.to_thread(env.cleanup_environment, task_id)
            await admission.release(task_id)


class TestHostMemoryReader:
    async def test_image_without_shell(self, tmp_path: Path) -> None:
        name = "tracker-memory-reader-" + uuid.uuid4().hex[:12]
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text(
            "FROM redis:7-alpine AS tools\nFROM scratch\n"
            "COPY --from=tools /bin/busybox /busybox\n"
            "COPY --from=tools /lib /lib\n"
            'ENTRYPOINT ["/busybox", "sleep", "120"]\n'
        )
        try:
            await docker("build", "-t", name, str(tmp_path))
            identity = await docker(
                "run",
                "-d",
                "--name",
                name,
                "--network",
                "none",
                "--memory",
                "32m",
                "--memory-swap",
                "32m",
                name,
            )
            assert await docker("inspect", "--format", "{{.State.Running}}", name) == "true"
            with pytest.raises(RuntimeError):
                await docker("exec", name, "sh", "-c", "true")
            measured = await admission.container_memory(docker, [identity])
            assert 0 < measured[identity] <= 32 * 1024 * 1024
            from services.test_container_memory import container_memory

            counters = (await container_memory(docker, [identity]))[identity]
            assert counters.cpu_periods is not None
            assert counters.cpu_throttled_usec is not None
            await docker("rm", "-f", name)
            assert await admission.container_memory(docker, [identity]) == {}
        finally:
            if await docker("ps", "-aq", "--filter", f"name=^{name}$"):
                await docker("rm", "-f", name)
            if await docker("image", "ls", "-q", name):
                await docker("image", "rm", name)


class TestUnrestrictedApplication:
    async def test_memory_can_grow_above_estimate(self, tmp_path: Path) -> None:
        from services.test_resources import MIB, TestResourceBudget, limit_test_services

        name = "tracker-soft-app-" + uuid.uuid4().hex[:12]
        manifest = tmp_path / "compose.json"
        command = (
            'awk \'BEGIN { for (i=0;i<300000;i++) a[i]=sprintf("%0500d",i); '
            'print "READY"; fflush(); system("sleep 10") }\''
        )
        services = {
            "app": {
                "image": "redis:7-alpine",
                "network_mode": "none",
                "entrypoint": ["sh", "-c"],
                "command": [command],
            }
        }
        limit_test_services(services, TestResourceBudget(128 * MIB, 1, 128), main_service="app")
        manifest.write_text(json.dumps({"services": services}))
        try:
            await docker(
                "compose",
                "--project-name",
                name,
                "--file",
                str(manifest),
                "run",
                "--name",
                name,
                "--no-deps",
                "-d",
                "app",
            )
            ready = False
            for _ in range(50):
                if "READY" in await docker("logs", name):
                    ready = True
                    break
                await asyncio.sleep(0.2)
            assert ready
            info = json.loads(await docker("inspect", name))[0]
            assert info["HostConfig"]["Memory"] == info["HostConfig"]["MemorySwap"] == 0
            assert info["HostConfig"]["PidsLimit"] == 128
            measured = await admission.container_memory(docker, [info["Id"]])
            assert measured[info["Id"]] > 128 * MIB
        finally:
            if await docker("ps", "-aq", "--filter", f"name=^{name}$"):
                await docker("rm", "-f", name)
            await docker("compose", "--project-name", name, "--file", str(manifest), "down")


class TestLiveGradualAdmission:
    async def test_three_containers_use_fresh_measurements(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        runs = [uuid.uuid4() for _ in range(3)]
        names = [f"tracker-check-{run.hex}-run" for run in runs]
        try:
            for run, name in zip(runs, names, strict=True):
                async with asyncio.timeout(90):
                    while True:
                        ticket, _ = await admission.acquire(
                            docker=docker,
                            run_id=run,
                            profile={},
                            build=False,
                            limits=admission.Policy(),
                        )
                        if ticket:
                            break
                        await asyncio.sleep(admission.SAMPLE_SECONDS)
                await docker(
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--label",
                    f"tracker.test_run={run}",
                    "--network",
                    "none",
                    "--cpus",
                    "0.25",
                    "--pids-limit",
                    "32",
                    "--entrypoint",
                    "sh",
                    "redis:7-alpine",
                    "-c",
                    "sleep 120",
                )
            info = json.loads(await docker("inspect", *names))
            assert all(row["State"]["Running"] for row in info)
            assert all(
                row["HostConfig"]["Memory"] == row["HostConfig"]["MemorySwap"] == 0 for row in info
            )
            fourth, reason = await admission.acquire(
                docker=docker,
                run_id=uuid.uuid4(),
                profile={},
                build=False,
                limits=admission.Policy(),
            )
            assert fourth is None and reason and "слота" in reason
            tickets = pool.read_json(pool.root() / "tickets.json")
            assert len(tickets) == 3 and {t["slot"] for t in tickets.values()} == {0, 1, 2}
        finally:
            for run, name in zip(runs, names, strict=True):
                if await docker("ps", "-aq", "--filter", f"name=^{name}$"):
                    await docker("rm", "-f", name)
                await admission.release(run)
        assert pool.read_json(pool.root() / "tickets.json") == {}


class TestParallelBuildCache:
    async def test_real_cache_is_read_by_parallel_builders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services import test_build_cache as cache

        monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
        context = tmp_path / "context"
        context.mkdir()
        (context / "Dockerfile").write_text(
            "FROM scratch\nCOPY dependency /prepared\nCOPY code /code\n"
        )
        (context / "dependency").write_text("подготовленный слой")
        (context / "code").write_text("проверка")
        repo = uuid.uuid4()
        prefix = "tracker-perf-cache-" + uuid.uuid4().hex[:10]
        builders: list[str] = []
        images: list[str] = []

        async def build(index: int) -> str:
            name = prefix + str(index)
            builders.append(name)
            images.append(name + ":latest")
            manifest = tmp_path / f"{name}.json"
            manifest.write_text(
                json.dumps(
                    {
                        "services": {
                            "app": {
                                "image": name + ":latest",
                                "build": {"context": str(context)},
                            }
                        }
                    }
                )
            )
            run = Run(id=uuid.uuid4(), task_id=uuid.uuid4(), repository_id=repo)
            with cache.build_cache(run=run, manifest=manifest) as state:
                assert state == ("cold" if index == 0 else "available")
                # Та же версия Compose 2.33, что в образе исполнителя, вместо
                # установленного на Mac Compose 5 с другой политикой Bake.
                script = (
                    f"trap 'docker buildx rm --force {name} >/dev/null 2>&1' EXIT; "
                    f"docker buildx create --name {name} --driver docker-container "
                    "--driver-opt cpu-shares=1024 --driver-opt default-load=true && "
                    f'docker compose --progress=plain -p {name} -f "$1" build --builder {name}'
                )
                process = await asyncio.create_subprocess_exec(
                    "docker",
                    "run",
                    "--rm",
                    "--name",
                    name + "-cli",
                    "--network",
                    "none",
                    "-v",
                    "/var/run/docker.sock:/var/run/docker.sock",
                    "-v",
                    f"{tmp_path}:{tmp_path}",
                    "-e",
                    "COMPOSE_BAKE=false",
                    "docker:27.5.1-cli",
                    "sh",
                    "-c",
                    script,
                    "probe",
                    str(manifest),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                try:
                    async with asyncio.timeout(180):
                        output, _ = await process.communicate()
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                assert process.returncode == 0, output.decode()[-1500:]
                return output.decode()

        try:
            await build(0)
            results = await asyncio.gather(build(1), build(2))
            assert all("importing cache manifest" in text and "CACHED" in text for text in results)
            assert cache.cache_state(repo) == "available"
            assert not list(tmp_path.rglob("*.next"))
        finally:
            for name in builders:
                for container_name in (name + "-cli", "buildx_buildkit_" + name + "0"):
                    if await docker("ps", "-aq", "--filter", f"name=^{container_name}$"):
                        await docker("rm", "-f", "-v", container_name)
                volume = "buildx_buildkit_" + name + "0_state"
                if await docker("volume", "ls", "-q", "--filter", f"name=^{volume}$"):
                    await docker("volume", "rm", volume)
            for image in images:
                if await docker("image", "ls", "-q", image):
                    await docker("image", "rm", image)
