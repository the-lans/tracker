"""Допуск параллельных проверок и сохранение резерва до подтверждённой очистки."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from db.models.test_runs import TestRun
from services import session_test_environment as environment
from services import session_test_environment_worker as worker
from services import test_admission as admission
from services import test_agent, test_runs
from services import test_service_pool as pool
from services.test_container_memory import MemorySnapshotError
from services.test_resources import MIB
from tasks.test_runs import execute_test_run

PROFILE = {"runner_image": "tracker-session:test", "memory_reservation_mb": 768}
REAL_OBSERVE_STARTUP = admission.observe_startup


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("services.disk_monitor.sample_filesystems", lambda: ([], []))
    monkeypatch.setattr(
        "services.disk_monitor.build_disk_reason", lambda *a, **k: (None, {"filesystems": []})
    )
    monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
    monkeypatch.setattr("services.test_run_lock.resolve_repos_root", lambda: tmp_path)
    monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(500 * MIB, {})))
    monkeypatch.setattr(admission, "observe_startup", lambda *_: False)


class TestAdmission:
    async def test_slot_limit(self, isolated: None) -> None:
        runs = [uuid.uuid4() for _ in range(4)]
        docker = AsyncMock()
        answers = await asyncio.gather(
            *[
                admission.acquire(
                    docker=docker,
                    run_id=run,
                    profile={**PROFILE, "memory_reservation_mb": 512},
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
                docker=docker, run_id=uuid.uuid4(), profile=PROFILE, build=False, limits=limits
            )
            assert ticket and reason is None
        ticket, reason = await admission.acquire(
            docker=docker, run_id=uuid.uuid4(), profile=PROFILE, build=False, limits=limits
        )
        assert ticket is None and reason is not None and "памяти" in reason

    async def test_persistent_reservation(self, isolated: None) -> None:
        run = uuid.uuid4()
        docker = AsyncMock()
        first, _ = await admission.acquire(
            docker=docker, run_id=run, profile=PROFILE, build=False, limits=admission.Policy()
        )
        second, _ = await admission.acquire(
            docker=docker, run_id=run, profile=PROFILE, build=False, limits=admission.Policy()
        )
        assert first == second
        await admission.release(run)
        await admission.release(run)
        assert not pool.read_json(pool.root() / "tickets.json")

    async def test_build_budget(self, isolated: None) -> None:
        docker = AsyncMock()
        ticket, _ = await admission.acquire(
            docker=docker,
            run_id=uuid.uuid4(),
            profile=PROFILE,
            build=True,
            limits=admission.Policy(),
        )
        assert ticket and ticket["memory"] == 768 * MIB
        second, reason = await admission.acquire(
            docker=docker,
            run_id=uuid.uuid4(),
            profile=PROFILE,
            build=True,
            limits=admission.Policy(),
        )
        assert second and reason is None
        assert second["memory"] == 768 * MIB

    async def test_memory_growth(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        run = uuid.uuid4()
        docker = AsyncMock()
        await admission.acquire(
            docker=docker,
            run_id=run,
            profile={**PROFILE, "memory_reservation_mb": 512},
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
            docker=docker,
            run_id=uuid.uuid4(),
            profile=PROFILE,
            build=False,
            limits=admission.Policy(),
        )
        assert ticket is None and reason is not None and "памяти" in reason

    async def test_budget_reduction(self, isolated: None) -> None:
        run = uuid.uuid4()
        docker = AsyncMock()
        old, _ = await admission.acquire(
            docker=docker, run_id=run, profile=PROFILE, build=False, limits=admission.Policy()
        )
        current, _ = await admission.acquire(
            docker=docker,
            run_id=run,
            profile=PROFILE,
            build=False,
            limits=admission.Policy(memory=1024 * MIB, parallel=1),
        )
        assert old == current
        other, reason = await admission.acquire(
            docker=docker,
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(memory=1024 * MIB, parallel=1),
        )
        assert other is None and reason

    async def test_host_pressure(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(admission, "host_available", lambda: 256 * MIB)
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile=PROFILE,
            build=False,
            limits=admission.Policy(),
        )
        assert ticket is None and reason is not None and "сервере" in reason

    @pytest.mark.parametrize("status", ["queued", "agent", "retrying"])
    @pytest.mark.parametrize("changed", [True, False])
    async def test_deferred_worker(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch, status: str, changed: bool
    ) -> None:

        run = SimpleNamespace(
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            status=status,
            check="unit",
            cancel_requested=False,
            profile={},
            resource_usage=None,
            execution_result=None,
        )
        db = AsyncMock()
        db.get.return_value = run
        context = AsyncMock()
        context.__aenter__.return_value = db
        monkeypatch.setattr(test_runs, "async_session_factory", lambda: context)
        monkeypatch.setattr(test_runs, "prepare_admission_profile", AsyncMock())
        monkeypatch.setattr(admission, "acquire", AsyncMock(return_value=(None, "Ожидание памяти")))
        defer = AsyncMock(return_value=changed)
        monkeypatch.setattr(test_runs, "_defer_for_resources", defer)
        dispatch = Mock()
        monkeypatch.setattr(execute_test_run, "apply_async", dispatch)
        assert await test_runs._execute_attempt(run.id) is (None if changed else False)
        defer.assert_awaited_once_with(run, "Ожидание памяти", {})
        dispatch.assert_not_called()  # Повтором владеет внешняя Celery-задача.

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
        profile = {
            "runner_image": "tracker-session:test",
            "services": ["postgres", "mysql", "redis"],
            "memory_reservation_mb": 768,
        }
        answers = [
            await admission.acquire(
                docker=AsyncMock(),
                run_id=uuid.uuid4(),
                profile=profile,
                build=False,
                limits=admission.Policy(),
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
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            profile={},
            resource_usage=None,
            check="unit",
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
        monkeypatch.setattr(test_agent, "prepare_admission_profile", AsyncMock())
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
            docker=AsyncMock(),
            run_id=run,
            profile={
                "runner_image": "tracker-session:test",
                "services": ["postgres", "mysql", "redis"],
            },
            build=True,
            limits=admission.Policy(),
        )
        assert ticket and reason is None
        assert await admission.build_limit(AsyncMock(), run) == 512 * MIB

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
        assert admission.required_memory({}, build=False) == 256 * MIB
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
                return json.dumps(
                    {
                        "id": "a" * 64,
                        "name": "tracker-check-example",
                        "run": "run",
                        "pool": "",
                        "environment": "",
                        "agent": "",
                        "service": "",
                    }
                )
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
                docker=AsyncMock(),
                run_id=run,
                profile={"memory_reservation_mb": 768},
                build=False,
                limits=admission.Policy(),
            )
            if ticket is None:
                break
            cap = await admission.runtime(AsyncMock(), run, {"memory_reservation_mb": 768})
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
            docker=AsyncMock(), run_id=run, profile={}, build=False, limits=admission.Policy()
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
                return json.dumps(
                    {
                        "id": "a" * 64,
                        "name": "tracker-check-example",
                        "run": "run",
                        "pool": "",
                        "environment": "",
                        "agent": "",
                        "service": "",
                    }
                )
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
            docker=AsyncMock(),
            run_id=run,
            profile={"memory_reservation_mb": 128},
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
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={"memory_reservation_mb": 128},
            build=False,
            limits=admission.Policy(),
        )
        assert next_ticket is None and reason and "памяти" in reason
        assert str(run) in pool.read_json(pool.root() / "tickets.json")
        assert ticket["memory"] == 128 * MIB

    @pytest.mark.parametrize("include_agents", [False, True])
    async def test_worker_actual_memory_is_not_counted_twice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, include_agents: bool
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
                    TestContainerMemory("c", "agent", "agent", MemoryUsage(150 * MIB, 50 * MIB)),
                ]
            ),
        )
        shared, runs = await admission.usage(AsyncMock(), include_agents=include_agents)
        assert shared + admission.CONTROLLER_RESERVE == (550 + (200 if include_agents else 0)) * MIB
        assert runs == {"app": 80 * MIB}


@pytest.fixture
def startup(isolated: None, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(admission, "observe_startup", REAL_OBSERVE_STARTUP)
    monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
    return clock


class TestGradualAdmission:
    async def test_parallel_requests_wait_for_distinct_samples(
        self, startup: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        first, _ = await admission.acquire(
            docker=AsyncMock(), run_id=run, profile={}, build=True, limits=admission.Policy()
        )
        assert first and first["memory"] == 512 * MIB
        measured = {f"buildx_buildkit_tracker-check-{run.hex}": 400 * MIB}
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(500 * MIB, measured)))
        for _ in range(3):
            ticket, reason = await admission.acquire(
                docker=AsyncMock(),
                run_id=uuid.uuid4(),
                profile={},
                build=False,
                limits=admission.Policy(),
            )
            assert ticket is None and reason and "первых замеров" in reason
        saved = pool.read_json(pool.root() / "tickets.json")[str(run)]
        assert saved["observed_samples"] == 1
        startup[0] += 10
        second, _ = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
        )
        assert second and second["slot"] != first["slot"]

    async def test_current_growth_overrides_small_estimate(
        self, startup: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        await admission.acquire(
            docker=AsyncMock(), run_id=run, profile={}, build=False, limits=admission.Policy()
        )
        monkeypatch.setattr(
            admission,
            "usage",
            AsyncMock(return_value=(500 * MIB, {f"tracker-check-{run.hex}-run": 1900 * MIB})),
        )
        await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
        )
        startup[0] += 10
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
        )
        assert ticket is None and reason and "памяти" in reason
        assert str(run) in pool.read_json(pool.root() / "tickets.json")

    async def test_phase_transition_releases_build_reserve(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        run = uuid.uuid4()
        profile = {
            "memory_history": {
                "estimates": {
                    "build": {"memory": 1200 * MIB, "source": "history", "samples": 4},
                    "run": {"memory": 300 * MIB, "source": "history", "samples": 4},
                }
            }
        }
        ticket, _ = await admission.acquire(
            docker=AsyncMock(), run_id=run, profile=profile, build=True, limits=admission.Policy()
        )
        assert ticket and ticket["memory"] == 1200 * MIB
        assert await admission.runtime(AsyncMock(), run, profile) == 300 * MIB
        saved = pool.read_json(pool.root() / "tickets.json")[str(run)]
        assert saved["stage"] == "run" and saved["observed_samples"] == 0

    async def test_waiting_transition_does_not_hold_removed_builder(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        run = uuid.uuid4()
        await admission.acquire(
            docker=AsyncMock(), run_id=run, profile={}, build=True, limits=admission.Policy()
        )
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(2500 * MIB, {})))
        with pytest.raises(admission.ResourceWait):
            await admission.runtime(AsyncMock(), run, {})
        saved = pool.read_json(pool.root() / "tickets.json")[str(run)]
        assert saved["memory"] == 0 and saved["stage"] == "waiting"

    def test_old_tickets_keep_reservation(self) -> None:
        ticket = {str(uuid.uuid4()): {"memory": 700 * MIB, "slot": 0}}
        assert not REAL_OBSERVE_STARTUP(ticket, {})
        assert admission.committed(ticket, {}) == 700 * MIB


class TestObservedReservations:
    def test_peak_is_kept_until_phase_changes(self) -> None:
        run = uuid.uuid4()
        ticket = {"memory": 256 * MIB, "admitted_at": 0, "stage": "run"}
        tickets = {str(run): ticket}
        REAL_OBSERVE_STARTUP(tickets, {f"tracker-check-{run.hex}-run": 700 * MIB})
        assert (
            admission.committed(tickets, {f"tracker-check-{run.hex}-run": 100 * MIB}) == 700 * MIB
        )
        admission.begin_stage(ticket, "waiting", 0)
        assert admission.committed(tickets, {}) == 0

    @pytest.mark.parametrize("kind", ["agent", "environment"])
    def test_other_execution_modes_do_not_wait_for_application_container(self, kind: str) -> None:
        tickets = {str(uuid.uuid4()): {"memory": 256 * MIB, "admitted_at": 0, "kind": kind}}
        assert not REAL_OBSERVE_STARTUP(tickets, {})

    def test_host_guard_includes_unmaterialized_reservations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "host_available", lambda: 1024 * MIB)
        tickets = {str(uuid.uuid4()): {"memory": 768 * MIB}}
        free, host = admission.free_memory(3072 * MIB, 0, tickets, {}, 0)
        assert host == 1024 * MIB and free == 256 * MIB


class TestCleanupObservation:
    async def test_short_run_with_failed_cleanup_does_not_block_free_slots(
        self, startup: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        original, _ = await admission.acquire(
            docker=AsyncMock(), run_id=run, profile={}, build=False, limits=admission.Policy()
        )
        assert original
        await admission.mark_cleanup(run)
        await admission.mark_cleanup(run)
        startup[0] += 10
        another, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
        )
        assert another and reason is None and another["slot"] != original["slot"]
        held = pool.read_json(pool.root() / "tickets.json")[str(run)]
        assert held["stage"] == "cleanup" and held["memory"] == original["memory"]
        assert held["observed_samples"] == 0

    async def test_cleanup_keeps_peak_and_reservation(
        self, startup: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        await admission.acquire(
            docker=AsyncMock(), run_id=run, profile={}, build=False, limits=admission.Policy()
        )
        tickets = pool.read_json(pool.root() / "tickets.json")
        tickets[str(run)]["observed_peak"] = 1900 * MIB
        pool.write_json(pool.root() / "tickets.json", tickets)
        await admission.mark_cleanup(run)
        another, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
        )
        assert another is None and reason and "памяти" in reason
        assert pool.read_json(pool.root() / "tickets.json")[str(run)]["observed_peak"] == 1900 * MIB
        await admission.release(run)
        await admission.mark_cleanup(run)
        assert pool.read_json(pool.root() / "tickets.json") == {}


class TestAgentHandoff:
    async def test_handoff_refreshes_history_and_startup_without_releasing_slot(
        self, startup: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        original, _ = await admission.acquire(
            docker=AsyncMock(),
            run_id=run,
            profile={"_agent": True},
            build=False,
            limits=admission.Policy(),
        )
        profile = {
            "memory_history": {
                "estimates": {
                    "run": {"memory": 900 * MIB, "source": "history", "samples": 3},
                    "build": {"memory": 1000 * MIB, "source": "history", "samples": 3},
                }
            }
        }
        handed, reason = await admission.acquire(
            docker=AsyncMock(), run_id=run, profile=profile, build=True, limits=admission.Policy()
        )
        assert original and handed and reason is None
        assert handed["slot"] == original["slot"] and handed["kind"] == "run"
        assert handed["memory"] == 1000 * MIB
        assert await admission.build_limit(AsyncMock(), run) == 1000 * MIB
        assert await admission.runtime(AsyncMock(), run, profile) == 900 * MIB
        other, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
        )
        assert other is None and reason and "первых замеров" in reason

    async def test_insufficient_memory_keeps_agent_ticket(
        self, startup: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run = uuid.uuid4()
        original, _ = await admission.acquire(
            docker=AsyncMock(),
            run_id=run,
            profile={"_agent": True},
            build=False,
            limits=admission.Policy(),
        )
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(2300 * MIB, {})))
        handed, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=run,
            profile={"memory_reservation_mb": 900},
            build=False,
            limits=admission.Policy(),
        )
        assert handed is None and reason and "памяти" in reason
        assert pool.read_json(pool.root() / "tickets.json")[str(run)] == original

    async def test_handoff_preserves_existing_slot_after_policy_reduction(
        self, startup: list[float]
    ) -> None:
        run = uuid.uuid4()
        original, _ = await admission.acquire(
            docker=AsyncMock(),
            run_id=run,
            profile={"_agent": True},
            build=False,
            limits=admission.Policy(),
        )
        await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={"_agent": True},
            build=False,
            limits=admission.Policy(),
        )
        reduced = admission.Policy(memory=1024 * MIB, parallel=1)
        handed, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=run,
            profile={"memory_reservation_mb": 900},
            build=False,
            limits=reduced,
        )
        assert original and handed and reason is None
        assert handed["slot"] == original["slot"] and handed["budget"] == original["budget"]
        assert handed["memory"] == 900 * MIB
        third, reason = await admission.acquire(
            docker=AsyncMock(), run_id=uuid.uuid4(), profile={}, build=False, limits=reduced
        )
        assert third is None and reason and "слота" in reason


async def test_late_adapter_reserves_pool_before_provision(
    isolated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
    monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(1000 * MIB, {})))
    run = uuid.uuid4()
    ticket, reason = await admission.acquire(
        docker=AsyncMock(),
        run_id=run,
        profile={"memory_reservation_mb": 256},
        build=False,
        limits=admission.Policy(),
    )
    assert ticket and reason is None
    with pytest.raises(admission.ResourceWait):
        await admission.reserve_pool(AsyncMock(), run, ["postgres", "mysql", "redis"])
    saved = pool.read_json(pool.root() / "tickets.json")[str(run)]
    assert saved["pool_roles"] == ["postgres", "mysql", "redis"]


class TestAgentDeadlock:
    async def test_agent_reservation(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(admission, "usage", AsyncMock(return_value=(500 * MIB, {})))
        profile = {
            "_agent": True,
            "memory_history": {"estimates": {"build": {"memory": 1000 * MIB, "source": "history"}}},
        }
        runs = [uuid.uuid4() for _ in range(3)]
        admitted = []
        for run in runs:
            ticket, _ = await admission.acquire(
                docker=AsyncMock(),
                run_id=run,
                profile=profile,
                build=True,
                limits=admission.Policy(),
            )
            if ticket:
                admitted.append(run)
        assert len(admitted) == 1
        # Допущенный агент способен передать слот исполнителю, а не ждать двух других.
        handed, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=admitted[0],
            profile={k: v for k, v in profile.items() if k != "_agent"},
            build=True,
            limits=admission.Policy(),
        )
        assert handed and reason is None and handed["kind"] == "run"
        assert handed["memory"] == 1000 * MIB

    async def test_prepare_before_admission(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        run = SimpleNamespace(
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            profile={},
            resource_usage=None,
            check="unit",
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

        async def prepare(value: object) -> None:
            assert value is run
            run.profile = {"memory_history": {"estimates": {"build": {"memory": 1000 * MIB}}}}

        async def acquire(*args: object, **kwargs: object) -> tuple[None, str]:
            assert run.profile["memory_history"]["estimates"]["build"]["memory"] == 1000 * MIB
            return None, "Ожидание памяти"

        monkeypatch.setattr(test_agent, "prepare_admission_profile", prepare)
        monkeypatch.setattr(admission, "acquire", acquire)
        route = AsyncMock()
        monkeypatch.setattr(test_agent, "ci_agent_route", route)
        assert await test_agent._execute_owned_ci_agent(run.id)
        route.assert_not_awaited()


class TestSnapshotDiagnostics:
    @pytest.mark.parametrize("trusted", [False, True])
    async def test_safe_reason(
        self,
        isolated: None,
        monkeypatch: pytest.MonkeyPatch,
        trusted: bool,
    ) -> None:

        error = (
            MemorySnapshotError("Контейнеры изменились во время замера памяти")
            if trusted
            else RuntimeError("credentials=secret")
        )
        monkeypatch.setattr(admission, "usage", AsyncMock(side_effect=error))
        diagnostics: dict[str, object] = {}
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=admission.Policy(),
            diagnostics=diagnostics,
        )
        assert ticket is None and reason and "secret" not in reason
        assert "secret" not in str(diagnostics)
        assert "snapshot_error" in diagnostics
        assert ("Контейнеры изменились" in reason) == trusted


class TestDiskWaiterQueue:
    @pytest.fixture
    def older_builder(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
        from collections.abc import AsyncIterator
        from contextlib import asynccontextmanager

        old = SimpleNamespace(id=uuid.uuid4(), profile={}, source="manual", check="unit")
        db = AsyncMock()
        db.execute.return_value = Mock(all=Mock(return_value=[old]))

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncMock]:
            yield db

        monkeypatch.setattr(admission, "async_session_factory", session)
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        monkeypatch.setattr(admission, "build_admission_disk_reason", lambda *a, **k: ("Диск", {}))
        return old

    def new_run(self, memory: int = 128, *, status: str = "queued") -> TestRun:
        from datetime import UTC, datetime

        return TestRun(
            id=uuid.uuid4(),
            status=status,
            cancel_requested=False,
            created_at=datetime.now(UTC),
            profile={**PROFILE, "memory_reservation_mb": memory},
        )

    async def test_failed_admission_does_not_spend_bypasses(
        self, older_builder: SimpleNamespace
    ) -> None:
        docker = AsyncMock()
        for _ in range(admission.MAX_DISK_WAITER_BYPASSES + 1):
            run = self.new_run(memory=5000)
            assert await admission.queue_predecessor(run, docker) is None
            ticket, reason = await admission.acquire(
                docker=docker,
                run_id=run.id,
                profile=run.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=run,
            )
            assert ticket is None and reason and "бюджета" in reason
        light = self.new_run()
        ticket, reason = await admission.acquire(
            docker=docker,
            run_id=light.id,
            profile=light.profile,
            build=False,
            limits=admission.Policy(),
            queued_run=light,
        )
        assert ticket is not None and reason is None

    async def test_successful_admissions_are_bounded_and_idempotent(
        self, older_builder: SimpleNamespace
    ) -> None:
        docker = AsyncMock()
        first = None
        for _ in range(admission.MAX_DISK_WAITER_BYPASSES):
            run = self.new_run()
            first = first or run
            # Любое число предварительных проверок не списывает допуск.
            for _ in range(4):
                assert await admission.queue_predecessor(run, docker) is None
            ticket, reason = await admission.acquire(
                docker=docker,
                run_id=run.id,
                profile=run.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=run,
            )
            assert ticket is not None and reason is None
            assert (
                await admission.acquire(
                    docker=docker,
                    run_id=run.id,
                    profile=run.profile,
                    build=False,
                    limits=admission.Policy(),
                    queued_run=run,
                )
            )[0] == ticket
            await admission.release(run.id)
            await admission.release(run.id)
        next_run = self.new_run()
        assert await admission.queue_predecessor(next_run, docker)
        assert (
            await admission.acquire(
                docker=docker,
                run_id=next_run.id,
                profile=next_run.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=next_run,
            )
        )[0] is None
        assert first is not None
        # Явный повтор того же запроса не является новым обходом.
        assert (
            await admission.acquire(
                docker=docker,
                run_id=first.id,
                profile=first.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=first,
            )
        )[0] is not None

    async def test_parallel_admissions_recheck_last_bypass(
        self, older_builder: SimpleNamespace
    ) -> None:
        pool.write_json(
            pool.root() / admission.BYPASS_HISTORY_FILE,
            {str(older_builder.id): [str(uuid.uuid4()), str(uuid.uuid4())]},
        )
        runs = [self.new_run(), self.new_run()]
        docker = AsyncMock()
        assert all([await admission.queue_predecessor(r, docker) is None for r in runs])
        results = await asyncio.gather(
            *[
                admission.acquire(
                    docker=docker,
                    run_id=r.id,
                    profile=r.profile,
                    build=False,
                    limits=admission.Policy(),
                    queued_run=r,
                )
                for r in runs
            ]
        )
        assert sum(ticket is not None for ticket, _ in results) == 1

    async def test_slot_wait_does_not_spend_bypasses(self, older_builder: SimpleNamespace) -> None:
        identifiers = [uuid.uuid4() for _ in range(3)]
        pool.write_json(
            pool.root() / "tickets.json",
            {
                str(identifier): {"slot": i, "memory": 128 * MIB, "stage": "run"}
                for i, identifier in enumerate(identifiers)
            },
        )
        docker = AsyncMock()
        for _ in range(4):
            run = self.new_run()
            assert await admission.queue_predecessor(run, docker) is None
            ticket, reason = await admission.acquire(
                docker=docker,
                run_id=run.id,
                profile=run.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=run,
            )
            assert ticket is None and reason and "слота" in reason
        await admission.release(identifiers[0])
        light = self.new_run()
        assert (
            await admission.acquire(
                docker=docker,
                run_id=light.id,
                profile=light.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=light,
            )
        )[0] is not None

    async def test_agent_handoff_preserves_bypass(self, older_builder: SimpleNamespace) -> None:
        docker = AsyncMock()
        run = self.new_run(status="agent")
        ticket, _ = await admission.acquire(
            docker=docker,
            run_id=run.id,
            profile={**run.profile, "_agent": True},
            build=False,
            limits=admission.Policy(),
            queued_run=run,
        )
        assert ticket is not None and ticket["disk_waiters"] == [str(older_builder.id)]
        handed, _ = await admission.acquire(
            docker=docker,
            run_id=run.id,
            profile=run.profile,
            build=False,
            limits=admission.Policy(),
            queued_run=run,
        )
        assert handed is not None and handed["disk_waiters"] == ticket["disk_waiters"]
        await admission.release(run.id)
        assert pool.read_json(pool.root() / admission.BYPASS_HISTORY_FILE)[
            str(older_builder.id)
        ] == [str(run.id)]

    async def test_ready_builder_keeps_priority(
        self, older_builder: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission, "build_admission_disk_reason", lambda *a, **k: (None, {}))
        run = self.new_run()
        assert await admission.queue_predecessor(run, AsyncMock())
        assert (
            await admission.acquire(
                docker=AsyncMock(),
                run_id=run.id,
                profile=run.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=run,
            )
        )[0] is None

    async def test_release_interruption_does_not_double_count_admission(
        self,
        older_builder: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        docker = AsyncMock()
        first = self.new_run()
        ticket, _ = await admission.acquire(
            docker=docker,
            run_id=first.id,
            profile=first.profile,
            build=False,
            limits=admission.Policy(),
            queued_run=first,
        )
        assert ticket is not None
        original_write = pool.write_json

        def fail_ticket_write(path: Path, value: dict[str, Any]) -> None:
            if path.name == "tickets.json":
                raise OSError("temporary storage failure")
            original_write(path, value)

        with monkeypatch.context() as scoped:
            scoped.setattr(admission, "write_json", fail_ticket_write)
            with pytest.raises(OSError):
                await admission.release(first.id)
        # История и активная резервация содержат один и тот же ID.
        for _ in range(admission.MAX_DISK_WAITER_BYPASSES - 1):
            run = self.new_run()
            ticket, reason = await admission.acquire(
                docker=docker,
                run_id=run.id,
                profile=run.profile,
                build=False,
                limits=admission.Policy(),
                queued_run=run,
            )
            assert ticket is not None and reason is None
            await admission.release(run.id)
        await admission.release(first.id)
        assert await admission.queue_predecessor(self.new_run(), docker)

    async def test_memory_wait_does_not_trigger_disk_measurement(
        self, isolated: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disk = Mock()
        monkeypatch.setattr(admission, "build_admission_disk_reason", disk)
        details: dict[str, Any] = {}
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={**PROFILE, "memory_reservation_mb": 5000},
            build=True,
            limits=admission.Policy(),
            diagnostics=details,
        )
        assert ticket is None and reason and not details.get("disk_pressure")
        disk.assert_not_called()
