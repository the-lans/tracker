"""Чистые базы на старте, подтверждённая и повторяемая очистка."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from services import test_admission as admission
from services import test_service_pool as pool
from services.errors import ValidationError


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
    monkeypatch.setattr(pool, "ensure_services", AsyncMock())
    monkeypatch.setattr(pool, "owned", AsyncMock(return_value={"State": {"Running": True}}))


class TestServicePool:
    async def test_creation_journal(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        run = uuid.uuid4()
        calls = []

        async def sql(docker: pool.Docker, role: str, statement: str) -> str:
            assert pool.lease_path(run).is_file()
            calls.append(statement)
            return ""

        monkeypatch.setattr(pool, "sql", sql)
        monkeypatch.setattr(pool, "redis", AsyncMock(return_value="OK"))
        values = await pool.provision(AsyncMock(), run, 0, ["postgres", "mysql", "redis"])
        assert values["POSTGRES_DB"] == pool.database_names(run)[0]
        assert values["MYSQL_DB_USER"] != "root"
        assert values["POSTGRES_USER"] != "postgres"
        assert "runner:" in values["CELERY_BROKER_URL"]
        assert "CREATEDB" not in " ".join(calls)
        assert sum(c.startswith("CREATE DATABASE") for c in calls) == 6
        assert sum("\\_" in c for c in calls if c.startswith("GRANT")) == 2
        with pytest.raises(ValidationError, match="не очищены"):
            await pool.provision(AsyncMock(), run, 0, ["postgres"])

    async def test_partial_creation(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        run = uuid.uuid4()
        monkeypatch.setattr(pool, "sql", AsyncMock(side_effect=RuntimeError("сбой создания")))
        with pytest.raises(RuntimeError):
            await pool.provision(AsyncMock(), run, 1, ["mysql"])
        assert pool.lease_path(run).exists()
        sql = AsyncMock(return_value="")
        monkeypatch.setattr(pool, "sql", sql)
        await pool.cleanup(AsyncMock(), run)
        await pool.cleanup(AsyncMock(), run)
        assert not pool.lease_path(run).exists()
        assert any("DROP USER" in call.args[2] for call in sql.await_args_list)

    async def test_failed_cleanup(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        run = uuid.uuid4()
        pool.write_json(pool.lease_path(run), {"roles": ["postgres"], "slot": 0})
        monkeypatch.setattr(pool, "sql", AsyncMock(return_value="still_exists"))
        with pytest.raises(RuntimeError, match="не удалена"):
            await pool.cleanup(AsyncMock(), run)
        assert pool.lease_path(run).exists()

    async def test_slot_cleanup(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        run = uuid.uuid4()
        pool.write_json(pool.lease_path(run), {"roles": ["redis"], "slot": 1})
        redis = AsyncMock(return_value="")
        monkeypatch.setattr(pool, "redis", redis)
        await pool.cleanup(AsyncMock(), run)
        calls = redis.await_args_list
        assert calls[0].args[1] == "FLUSHALL"
        assert all(c.kwargs["slot"] == 1 for c in calls)
        assert not pool.lease_path(run).exists()


class TestPoolConcurrency:
    async def test_parallel_databases(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entered = 0
        all_entered = asyncio.Event()
        release = asyncio.Event()

        async def sql(docker: pool.Docker, role: str, statement: str) -> str:
            nonlocal entered
            if statement.startswith("CREATE ROLE"):
                entered += 1
                if entered == 3:
                    all_entered.set()
                await release.wait()
            return ""

        monkeypatch.setattr(pool, "sql", sql)
        runs = [uuid.uuid4() for _ in range(3)]
        tasks = [
            asyncio.create_task(pool.provision(AsyncMock(), run, i, ["postgres"]))
            for i, run in enumerate(runs)
        ]
        try:
            await asyncio.wait_for(all_entered.wait(), 2)
            assert all(pool.lease_path(run).exists() for run in runs)
        finally:
            release.set()
            values = await asyncio.gather(*tasks)
        assert len({value["POSTGRES_DB"] for value in values}) == 3
        await asyncio.gather(*(pool.cleanup(AsyncMock(), run) for run in runs))
        assert not list(pool.root().glob("run-*.json"))

    async def test_cleanup_waits(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        run = uuid.uuid4()

        async def ensure(docker: pool.Docker, roles: list[str]) -> None:
            entered.set()
            await release.wait()

        monkeypatch.setattr(pool, "ensure_services", ensure)
        monkeypatch.setattr(pool, "sql", AsyncMock(return_value=""))
        preparation = asyncio.create_task(pool.provision(AsyncMock(), run, 0, ["postgres"]))
        await entered.wait()
        cleaning = asyncio.create_task(pool.cleanup(AsyncMock(), run))
        try:
            await asyncio.sleep(0)
            assert not cleaning.done()
            assert pool.lease_path(run).exists()
            # Даже зависшая подготовка не блокирует допуск независимого прогона.
            async with asyncio.timeout(1):
                async with admission.control_lock():
                    pass
        finally:
            release.set()
            await asyncio.gather(preparation, cleaning)
        assert not pool.lease_path(run).exists()

    async def test_cancelled_waiter(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        entered = asyncio.Event()

        async def waiter() -> None:
            entered.set()
            async with pool.resource_lock("cancelled"):
                pytest.fail("Блокировка ещё занята")

        async with pool.resource_lock("cancelled"):
            task = asyncio.create_task(waiter())
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        async with asyncio.timeout(1):
            async with pool.resource_lock("cancelled"):
                pass

    async def test_independent_services(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        created: set[str] = set()
        commands: list[tuple[str, ...]] = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def owned(docker: pool.Docker, kind: str, name: str) -> dict[str, Any] | None:
            return {"State": {"Running": True}} if name in created else None

        async def docker(*args: str) -> str:
            commands.append(args)
            if args[0] == "run":
                name = args[args.index("--name") + 1]
                assert name not in created
                created.add(name)
            elif args[:2] in (("network", "create"), ("volume", "create")):
                created.add(args[-1])
            return ""

        async def ready(**kwargs: object) -> None:
            if kwargs["role"] == "postgres":
                entered.set()
                await release.wait()

        monkeypatch.setattr(pool, "owned", owned)
        monkeypatch.setattr(pool, "_wait_ready", ready)
        first = asyncio.create_task(pool.ensure_services(docker, ["postgres"]))
        await entered.wait()
        second = asyncio.create_task(pool.ensure_services(docker, ["postgres"]))
        try:
            await asyncio.wait_for(pool.ensure_services(docker, ["redis-1"]), 1)
            assert not first.done() and not second.done()
        finally:
            release.set()
            await asyncio.gather(first, second)
        assert sum(c[0] == "run" and pool.pool_name() + "-postgres" in c for c in commands) == 1
        assert sum(c[:2] == ("network", "create") for c in commands) == 1
        assert pool.read_json(pool.root() / "ready.json") == {"postgres": True, "redis-1": True}


async def test_django_worker_databases_are_owned_and_cleaned(
    isolated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = uuid.uuid4()
    sql = AsyncMock(return_value="")
    monkeypatch.setattr(pool, "sql", sql)
    await pool.provision(AsyncMock(), run, 0, ["postgres", "mysql"], django_workers=2)
    databases = pool.read_json(pool.lease_path(run))["databases"]
    assert len(databases) == 5
    assert f"test_{pool.database_names(run)[0]}_gw0" in databases
    assert f"test_{pool.database_names(run)[0]}_gw1" in databases
    assert not any("CREATEDB" in c.args[2] for c in sql.await_args_list)
    sql.reset_mock()
    await pool.cleanup(AsyncMock(), run)
    statements = [c.args[2] for c in sql.await_args_list]
    for db in databases:
        assert f"DROP DATABASE IF EXISTS {db} WITH (FORCE)" in statements
        assert f"DROP DATABASE IF EXISTS `{db}`" in statements
    assert not pool.lease_path(run).exists()
