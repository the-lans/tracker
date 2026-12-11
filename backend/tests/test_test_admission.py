"""Допуск параллельных проверок и сохранение резерва до подтверждённой очистки."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services import session_test_environment as environment
from services import session_test_environment_worker as worker
from services import test_admission as admission
from services import test_agent, test_runs
from services import test_service_pool as pool
from services.test_resources import MIB
from tasks.test_runs import execute_test_run

PROFILE = {"pool_adapter": "generic"}


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
    monkeypatch.setattr("services.test_run_lock.resolve_repos_root", lambda: tmp_path)
    monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(500 * MIB, {})))


class TestAdmission:
    async def test_slot_limit(self, isolated: None) -> None:
        runs = [uuid.uuid4() for _ in range(4)]
        docker = AsyncMock()
        answers = await asyncio.gather(
            *[
                admission.acquire(
                    docker,
                    run,
                    {**PROFILE, "memory_reservation_mb": 512},
                    build=False,
                    limits=admission.Policy(),
                )
                for run in runs
            ]
        )
        tickets = [ticket for ticket, _ in answers if ticket]
        assert len(tickets) == 3
        assert {t["slot"] for t in tickets} == {0, 1, 2}
        reason = answers[-1][1]
        assert reason is not None and "слота" in reason

    async def test_memory_limit(self, isolated: None) -> None:
        docker = AsyncMock()
        limits = admission.Policy()
        for _ in range(2):
            ticket, reason = await admission.acquire(
                docker, uuid.uuid4(), PROFILE, build=False, limits=limits
            )
            assert ticket and reason is None
        ticket, reason = await admission.acquire(
            docker, uuid.uuid4(), PROFILE, build=False, limits=limits
        )
        assert ticket is None and reason is not None and "памяти" in reason

    async def test_persistent_reservation(self, isolated: None) -> None:
        run = uuid.uuid4()
        docker = AsyncMock()
        first, _ = await admission.acquire(
            docker, run, PROFILE, build=False, limits=admission.Policy()
        )
        second, _ = await admission.acquire(
            docker, run, PROFILE, build=False, limits=admission.Policy()
        )
        assert first == second
        await admission.release(run)
        await admission.release(run)
        assert not pool.read_json(pool.root() / "tickets.json")

    async def test_build_budget(self, isolated: None) -> None:
        docker = AsyncMock()
        ticket, _ = await admission.acquire(
            docker, uuid.uuid4(), PROFILE, build=True, limits=admission.Policy()
        )
        assert ticket and ticket["memory"] == 2048 * MIB
        second, reason = await admission.acquire(
            docker, uuid.uuid4(), PROFILE, build=True, limits=admission.Policy()
        )
        assert second is None and reason is not None and "памяти" in reason

    async def test_memory_growth(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        run = uuid.uuid4()
        docker = AsyncMock()
        await admission.acquire(
            docker,
            run,
            {**PROFILE, "memory_reservation_mb": 512},
            build=False,
            limits=admission.Policy(),
        )
        monkeypatch.setattr(
            admission,
            "usage",
            AsyncMock(
                return_value=(
                    500 * MIB,
                    {
                        "tracker-check-" + run.hex + "-run": 1800 * MIB,
                    },
                )
            ),
        )
        ticket, reason = await admission.acquire(
            docker, uuid.uuid4(), PROFILE, build=False, limits=admission.Policy()
        )
        assert ticket is None and reason is not None and "памяти" in reason

    async def test_budget_reduction(self, isolated: None) -> None:
        run = uuid.uuid4()
        docker = AsyncMock()
        old, _ = await admission.acquire(
            docker, run, PROFILE, build=False, limits=admission.Policy()
        )
        current, _ = await admission.acquire(
            docker,
            run,
            PROFILE,
            build=False,
            limits=admission.Policy(memory=1024 * MIB, parallel=1),
        )
        assert old == current
        other, reason = await admission.acquire(
            docker,
            uuid.uuid4(),
            {},
            build=False,
            limits=admission.Policy(memory=1024 * MIB, parallel=1),
        )
        assert other is None and reason

    async def test_host_pressure(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(admission, "host_available", lambda: 256 * MIB)
        ticket, reason = await admission.acquire(
            AsyncMock(), uuid.uuid4(), PROFILE, build=False, limits=admission.Policy()
        )
        assert ticket is None and reason is not None and "сервере" in reason

    async def test_deferred_worker(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:

        run = SimpleNamespace(
            id=uuid.uuid4(),
            status="queued",
            check="unit",
            cancel_requested=False,
            profile={},
            resource_usage=None,
        )
        db = AsyncMock()
        db.get.return_value = run
        context = AsyncMock()
        context.__aenter__.return_value = db
        monkeypatch.setattr(test_runs, "async_session_factory", lambda: context)
        monkeypatch.setattr(admission, "acquire", AsyncMock(return_value=(None, "Ожидание памяти")))
        update = AsyncMock()
        monkeypatch.setattr(test_runs, "update_run", update)
        dispatch = Mock()
        monkeypatch.setattr(execute_test_run, "apply_async", dispatch)
        assert await test_runs._execute_attempt(run.id) is None
        assert update.await_args is not None
        assert update.await_args.kwargs["resource_usage"]["wait_reason"] == "Ожидание памяти"
        dispatch.assert_called_once_with(args=[str(run.id)], countdown=5)

    async def test_confirmed_cleanup(
        self, isolated: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        run = uuid.uuid4()
        folder = tmp_path / str(run)
        folder.mkdir()
        pool.write_json(
            pool.root() / "tickets.json",
            {str(run): {"slot": 0, "memory": 1, "directory": str(folder)}},
        )
        db = AsyncMock()
        db.scalars.return_value = SimpleNamespace(all=lambda: [])
        context = AsyncMock()
        context.__aenter__.return_value = db
        monkeypatch.setattr(admission, "async_session_factory", lambda: context)
        cleanup = AsyncMock(side_effect=RuntimeError("очистка не подтверждена"))
        monkeypatch.setattr(pool, "cleanup", cleanup)
        await admission.recover_orphans(AsyncMock(return_value=""))
        assert str(run) in pool.read_json(pool.root() / "tickets.json")
        assert folder.exists()
        cleanup.side_effect = None
        await admission.recover_orphans(AsyncMock(return_value=""))
        assert pool.read_json(pool.root() / "tickets.json") == {}
        assert not folder.exists()

    async def test_cold_pool(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(0, {})))
        profile = {"pool_adapter": "shop-service"}
        answers = [
            await admission.acquire(
                AsyncMock(), uuid.uuid4(), profile, build=False, limits=admission.Policy()
            )
            for _ in range(3)
        ]
        assert sum(ticket is not None for ticket, _ in answers) == 1
        reason = answers[1][1]
        assert reason is not None and "памяти" in reason

    async def test_deferred_retry(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:

        db = AsyncMock()
        db.get.return_value = SimpleNamespace(
            status="retrying", next_attempt_at=None, cancel_requested=False
        )
        context = AsyncMock()
        context.__aenter__.return_value = db
        monkeypatch.setattr(test_runs, "async_session_factory", lambda: context)
        attempt = AsyncMock(side_effect=[True, None])
        monkeypatch.setattr(test_runs, "_execute_attempt", attempt)
        monkeypatch.setattr(
            test_runs, "schedule_infrastructure_retry", AsyncMock(return_value=False)
        )
        await asyncio.wait_for(test_runs.execute_run(uuid.uuid4()), 1)
        assert attempt.await_count == 2

    async def test_ci_wait(
        self, isolated: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        run = SimpleNamespace(
            id=uuid.uuid4(), task_id=uuid.uuid4(), profile={}, resource_usage=None, check="unit"
        )
        db = AsyncMock()
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: run)
        db.get.return_value = SimpleNamespace(code="RR-123", created_by=uuid.uuid4())
        context = AsyncMock()
        context.__aenter__.return_value = db
        monkeypatch.setattr(test_agent, "async_session_factory", lambda: context)
        monkeypatch.setattr(test_agent, "cancelled", AsyncMock(return_value=False))
        monkeypatch.setattr(test_agent, "session_config_dir", lambda _: tmp_path)
        monkeypatch.setattr(test_agent, "update_run", AsyncMock())
        monkeypatch.setattr(admission, "acquire", AsyncMock(return_value=(None, "Ожидание памяти")))
        route = AsyncMock()
        monkeypatch.setattr(test_agent, "ci_agent_route", route)
        assert await test_agent._execute_owned_ci_agent(run.id)
        route.assert_not_awaited()

    async def test_manual_wait(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:

        monkeypatch.setattr(admission, "acquire", AsyncMock(return_value=(None, "Ожидание памяти")))
        prepare = AsyncMock()
        monkeypatch.setattr(environment, "prepare_environment", prepare)
        result = await worker.run_environment_operation(uuid.uuid4(), "mysql,redis")
        assert result["status"] == "waiting_resources"
        prepare.assert_not_called()

    async def test_orphan_failure(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:

        ids = [uuid.uuid4(), uuid.uuid4()]
        pool.write_json(
            pool.root() / "tickets.json",
            {str(key): {"slot": slot, "memory": 1} for slot, key in enumerate(ids)},
        )
        db = AsyncMock()
        db.scalars.return_value = SimpleNamespace(all=lambda: [])
        context = AsyncMock()
        context.__aenter__.return_value = db
        monkeypatch.setattr(admission, "async_session_factory", lambda: context)
        recover = AsyncMock(side_effect=[RuntimeError("сбой очистки"), None])
        monkeypatch.setattr(admission, "_recover_orphan", recover)
        await admission.recover_orphans(AsyncMock())
        assert recover.await_count == 2

    async def test_cold_build(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(0, {})))
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        run = uuid.uuid4()
        ticket, reason = await admission.acquire(
            AsyncMock(),
            run,
            {"pool_adapter": "shop-service"},
            build=True,
            limits=admission.Policy(),
        )
        assert ticket and reason is None
        assert await admission.build_limit(AsyncMock(), run) == 2048 * MIB

    async def test_manual_rollback(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:

        monkeypatch.setattr(admission, "acquire", AsyncMock(return_value=({"slot": 0}, None)))
        release = AsyncMock()
        monkeypatch.setattr(admission, "release", release)

        def fail(*args: object, **kwargs: object) -> None:
            raise environment.EnvironmentError("сбой подготовки")

        monkeypatch.setattr(environment, "prepare_environment", fail)
        monkeypatch.setattr(environment, "inspect_owned", lambda *args: None)
        run = uuid.uuid4()
        with pytest.raises(environment.EnvironmentError):
            await worker.run_environment_operation(run, "redis")
        release.assert_awaited_once_with(run)


class TestCombinedMemory:
    def test_no_legacy_floor(self) -> None:
        assert admission.required_memory({}, build=False) == 768 * MIB
        assert (
            admission.required_memory(
                {"memory_reservation_mb": 1024, "shared_services": False}, build=False
            )
            == 1024 * MIB
        )

    @pytest.mark.parametrize("swap", [0, 2048])
    def test_host_includes_swap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: int
    ) -> None:
        memory = tmp_path / "meminfo"
        memory.write_text(f"MemAvailable: 524288 kB\nSwapFree: {swap * 1024} kB\n")
        monkeypatch.setattr(admission, "Path", lambda _: memory)
        assert admission.host_available() == (256 + swap) * MIB

    async def test_measured_swap_is_charged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)

        async def docker(*args: str) -> str:
            if args[0] == "ps":
                return "a" * 64 if "label=tracker.test_run" in args else ""
            if args[0] == "inspect":
                return '{"id":"' + "a" * 64 + '","name":"/tracker-check-example","running":true}'
            assert args[0] == "run"
            assert args[args.index("--entrypoint") + 1] == "sh"
            assert args[args.index("--memory") + 1] == "32m"
            return f"{'a' * 64} {100 * MIB} {200 * MIB}"

        shared, runs = await admission.usage(docker)
        assert shared == 0
        assert runs == {"tracker-check-example": 300 * MIB}

    async def test_parallel_estimates_reserve_admission_budget(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(500 * MIB, {})))
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        allocated = []
        for _ in range(3):
            run = uuid.uuid4()
            ticket, _ = await admission.acquire(
                AsyncMock(), run, {}, build=False, limits=admission.Policy()
            )
            if ticket is None:
                break
            cap = await admission.runtime(AsyncMock(), run, {})
            allocated.append(cap)
            saved = pool.read_json(pool.root() / "tickets.json")[str(run)]
            assert saved["memory"] == cap
        assert len(allocated) == 2
        assert (
            sum(allocated) + 500 * MIB + admission.CONTROLLER_RESERVE + admission.HEADROOM
            <= 3072 * MIB
        )

    @pytest.mark.parametrize("failure", [RuntimeError("container disappeared"), OSError("socket")])
    async def test_changed_containers_defer_admission(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch, failure: Exception
    ) -> None:
        monkeypatch.setattr(admission, "usage", AsyncMock(side_effect=failure))
        run = uuid.uuid4()
        ticket, reason = await admission.acquire(
            AsyncMock(), run, {}, build=False, limits=admission.Policy()
        )
        assert ticket is None and reason and "замер" in reason
        assert str(run) not in pool.read_json(pool.root() / "tickets.json")
        with pytest.raises(admission.ResourceWait):
            await admission.safe_usage(AsyncMock())

    async def test_disappeared_cgroup_retries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)

        async def docker(*args: str) -> str:
            if args[0] == "ps":
                return "a" * 64 if "label=tracker.test_run" in args else ""
            if args[0] == "inspect":
                return '{"id":"' + "a" * 64 + '","name":"/app","running":true}'
            assert args[0] == "run"
            return ""

        with pytest.raises(RuntimeError):
            await admission.usage(docker)

    async def test_invalid_container_id_is_not_executed(self) -> None:
        docker = AsyncMock()
        with pytest.raises(RuntimeError):
            await admission.container_memory(docker, ["untrusted"])
        docker.assert_not_called()

    @pytest.mark.parametrize("version,swap", [(2, True), (2, False), (1, True), (1, False)])
    async def test_host_reader_cgroup_formats(
        self, tmp_path: Path, version: int, swap: bool
    ) -> None:
        identity = "a" * 64
        host = tmp_path / "cgroup"
        host.mkdir()
        if version == 2:
            (host / "cgroup.controllers").touch()
            directory = host / "system.slice" / f"docker-{identity}.scope"
        else:
            directory = host / "memory" / "docker" / identity
        directory.mkdir(parents=True)
        ram_file = "memory.current" if version == 2 else "memory.usage_in_bytes"
        (directory / ram_file).write_text("100")
        if swap:
            filename = "memory.swap.current" if version == 2 else "memory.memsw.usage_in_bytes"
            (directory / filename).write_text("50" if version == 2 else "150")

        async def docker(*args: str) -> str:
            script = args[args.index("-c") + 1].replace("/host-cgroup", str(host))
            process = await asyncio.create_subprocess_exec(
                "sh",
                "-c",
                script,
                "reader",
                identity,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            output, error = await process.communicate()
            assert process.returncode == 0, error.decode()
            return output.decode()

        assert await admission.container_memory(docker, [identity]) == {
            identity: 150 if swap else 100
        }


class TestSoftAdmission:
    async def test_running_growth_defers_new_run_without_stopping_current(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        ticket, _ = await admission.acquire(
            AsyncMock(),
            run,
            {"memory_reservation_mb": 128},
            build=False,
            limits=admission.Policy(),
        )
        assert ticket
        monkeypatch.setattr(
            admission,
            "usage",
            AsyncMock(
                return_value=(
                    500 * MIB,
                    {
                        "tracker-check-" + run.hex + "-run": 2500 * MIB,
                    },
                )
            ),
        )
        next_ticket, reason = await admission.acquire(
            AsyncMock(),
            uuid.uuid4(),
            {"memory_reservation_mb": 128},
            build=False,
            limits=admission.Policy(),
        )
        assert next_ticket is None and reason and "памяти" in reason
        assert str(run) in pool.read_json(pool.root() / "tickets.json")
        assert ticket["memory"] == 128 * MIB

    async def test_worker_actual_memory_is_not_counted_twice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services.test_container_memory import MemoryUsage, TestContainerMemory

        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(
            admission,
            "read_test_memory",
            AsyncMock(
                return_value=[
                    TestContainerMemory("w", "worker", "worker", MemoryUsage(400 * MIB, 100 * MIB)),
                    TestContainerMemory("p", "pool", "pool", MemoryUsage(50 * MIB, 0)),
                    TestContainerMemory("a", "app", "application", MemoryUsage(60 * MIB, 20 * MIB)),
                ]
            ),
        )
        shared, runs = await admission.usage(AsyncMock())
        assert shared + admission.CONTROLLER_RESERVE == 550 * MIB
        assert runs == {"app": 80 * MIB}
