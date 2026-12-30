"""
Ожидание подготовки не занимает новый слот и не отменяет изоляцию прогонов.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from db.models.test_runs import TestRun as Run
from services import test_admission as admission
from services import test_build_cache as cache
from services import test_build_preparation as preparation
from services.test_resources import MIB
from services.test_run_recovery import INFRA_RETRY_DELAY_SECONDS, transient_infrastructure_error
from services.test_service_pool import read_json, root
from tests.test_test_admission import isolated as isolated


@pytest.fixture(autouse=True)
def cache_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache, "resolve_repos_root", lambda: tmp_path)
    monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))


class TestBuildPreparation:
    async def test_concurrent_cold_requests_share_one_producer(self, isolated: None) -> None:
        repository = uuid.uuid4()
        results = await asyncio.gather(
            *(
                admission.acquire(
                    docker=AsyncMock(),
                    run_id=uuid.uuid4(),
                    repository_id=repository,
                    profile={},
                    build=True,
                )
                for _ in range(3)
            )
        )
        assert sum(ticket is not None for ticket, _ in results) == 1
        assert [reason for ticket, reason in results if ticket is None] == [
            preparation.CACHE_WAIT_REASON,
            preparation.CACHE_WAIT_REASON,
        ]
        assert len(read_json(root() / "tickets.json")) == 1

    async def test_cold_build_waits(self, isolated: None) -> None:
        repository = uuid.uuid4()
        docker = AsyncMock()
        first_id, second_id = uuid.uuid4(), uuid.uuid4()
        first, _ = await admission.acquire(
            docker=docker,
            run_id=first_id,
            repository_id=repository,
            profile={},
            build=True,
        )
        assert first is not None
        second, reason = await admission.acquire(
            docker=docker,
            run_id=second_id,
            repository_id=repository,
            profile={},
            build=True,
        )
        assert second is None and reason == preparation.CACHE_WAIT_REASON
        assert set(read_json(root() / "tickets.json")) == {str(first_id)}
        assert first["repository_id"] == str(repository)
        owned, _ = await admission.acquire(
            docker=docker,
            run_id=first_id,
            repository_id=repository,
            profile={},
            build=True,
        )
        assert owned == first
        await admission.release(first_id)
        second, reason = await admission.acquire(
            docker=docker,
            run_id=second_id,
            repository_id=repository,
            profile={},
            build=True,
        )
        assert second is not None and reason is None

    @pytest.mark.parametrize("warm", [False, True])
    async def test_parallel_builds(self, isolated: None, warm: bool) -> None:
        repositories = [uuid.uuid4() for _ in range(3)]
        if warm:
            repositories = [repositories[0]] * 3
            path = cache.repository_cache_path(repositories[0]) / str(repositories[0]) / ("a" * 64)
            path.mkdir(parents=True)
            (path / "index.json").write_text('{"manifests": []}')
        for repository in repositories:
            ticket, reason = await admission.acquire(
                docker=AsyncMock(),
                run_id=uuid.uuid4(),
                repository_id=repository,
                profile={},
                build=True,
            )
            assert ticket is not None and reason is None
        assert len(read_json(root() / "tickets.json")) == 3

    async def test_ready_checks_keep_slots(self, isolated: None) -> None:
        repository = uuid.uuid4()
        preparation.postpone(repository)
        for _ in range(3):
            ticket, reason = await admission.acquire(
                docker=AsyncMock(),
                run_id=uuid.uuid4(),
                repository_id=repository,
                profile={"runner_image": "ready:test", "memory_reservation_mb": 128},
                build=False,
            )
            assert ticket is not None and reason is None

    async def test_network_wait_has_no_ticket(self, isolated: None) -> None:
        repository = uuid.uuid4()
        preparation.postpone(repository)
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            repository_id=repository,
            profile={},
            build=True,
        )
        assert ticket is None and reason == preparation.NETWORK_WAIT_REASON
        assert not read_json(root() / "tickets.json")

    async def test_queues_share_memory(self, isolated: None) -> None:
        limits = admission.Policy(memory=2048 * MIB)
        first_id = uuid.uuid4()
        ticket, _ = await admission.acquire(
            docker=AsyncMock(),
            run_id=first_id,
            repository_id=uuid.uuid4(),
            profile={},
            build=True,
            limits=limits,
        )
        assert ticket is not None
        ready, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            profile={"runner_image": "ready:test", "memory_reservation_mb": 768},
            build=False,
            limits=limits,
        )
        assert ready is None and reason is not None and "памяти" in reason
        assert set(read_json(root() / "tickets.json")) == {str(first_id)}

    async def test_queues_share_slot_limit(self, isolated: None) -> None:
        for build in (True, False, True):
            ticket, reason = await admission.acquire(
                docker=AsyncMock(),
                run_id=uuid.uuid4(),
                repository_id=uuid.uuid4(),
                profile={"memory_reservation_mb": 256},
                build=build,
            )
            assert ticket is not None and reason is None
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            profile={"runner_image": "ready:test", "memory_reservation_mb": 128},
            build=False,
        )
        assert ticket is None and reason is not None and "слота" in reason
        assert len(read_json(root() / "tickets.json")) == 3

    def test_pause_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = Mock(return_value=1000.0)
        monkeypatch.setattr(preparation, "time", SimpleNamespace(time=clock))
        repository = uuid.uuid4()
        preparation.postpone(repository)
        run_id = uuid.uuid4()
        assert (
            preparation.wait_reason(repository_id=repository, run_id=run_id, tickets={})
            == preparation.NETWORK_WAIT_REASON
        )
        clock.return_value += INFRA_RETRY_DELAY_SECONDS
        assert preparation.wait_reason(repository_id=repository, run_id=run_id, tickets={}) is None
        assert not list(cache.repository_cache_path(repository).glob("*.tmp"))

    @pytest.mark.parametrize("value", [None, "later", float("inf"), float("nan"), 10**400])
    def test_invalid_pause(self, value: object) -> None:
        repository = uuid.uuid4()
        directory = cache.repository_cache_path(repository)
        directory.mkdir(parents=True)
        (directory / preparation.NETWORK_WAIT_FILE).write_text(json.dumps({"retry_after": value}))
        assert (
            preparation.wait_reason(repository_id=repository, run_id=uuid.uuid4(), tickets={})
            is None
        )

    def test_pause_io_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "not-a-directory"
        path.touch()
        monkeypatch.setattr(preparation, "repository_cache_path", lambda _: path)
        preparation.postpone(uuid.uuid4())
        assert (
            preparation.wait_reason(repository_id=uuid.uuid4(), run_id=uuid.uuid4(), tickets={})
            is None
        )

    def test_cache_probe_is_shared(self, monkeypatch: pytest.MonkeyPatch) -> None:
        repository = uuid.uuid4()
        probe = Mock(return_value="cold")
        monkeypatch.setattr(preparation, "cache_state", probe)
        states: dict[uuid.UUID, str] = {}
        tickets = {str(uuid.uuid4()): {"stage": "build", "repository_id": str(repository)}}
        for _ in range(50):
            assert (
                preparation.wait_reason(
                    repository_id=repository,
                    run_id=uuid.uuid4(),
                    tickets=tickets,
                    cache_states=states,
                )
                == preparation.CACHE_WAIT_REASON
            )
        probe.assert_called_once_with(repository)


class TestPreparationQueue:
    async def test_bounded_bypass(self, isolated: None, monkeypatch: pytest.MonkeyPatch) -> None:
        repository = uuid.uuid4()
        producer = uuid.uuid4()
        older = SimpleNamespace(
            id=uuid.uuid4(), repository_id=repository, profile={}, source="manual", check="unit"
        )
        monkeypatch.setattr(admission, "policy", AsyncMock(return_value=admission.Policy()))
        monkeypatch.setattr(admission, "waiting_candidates", AsyncMock(return_value=[older]))
        ticket, _ = await admission.acquire(
            docker=AsyncMock(),
            run_id=producer,
            repository_id=repository,
            profile={},
            build=True,
        )
        assert ticket is not None
        for _ in range(admission.MAX_DISK_WAITER_BYPASSES):
            run = Run(
                id=uuid.uuid4(),
                status="queued",
                profile={"runner_image": "ready:test", "memory_reservation_mb": 128},
                created_at=datetime.now(UTC),
            )
            ticket, reason = await admission.acquire(
                docker=AsyncMock(),
                run_id=run.id,
                repository_id=uuid.uuid4(),
                profile=run.profile,
                build=False,
                queued_run=run,
            )
            assert ticket is not None and reason is None
            assert ticket["disk_waiters"] == [str(older.id)]
            await admission.release(run.id)
        latest = Run(
            id=uuid.uuid4(),
            status="queued",
            profile={"runner_image": "ready:test", "memory_reservation_mb": 128},
            created_at=datetime.now(UTC),
        )
        assert await admission.queue_predecessor(latest, AsyncMock()) is not None
        ticket, reason = await admission.acquire(
            docker=AsyncMock(),
            run_id=latest.id,
            repository_id=uuid.uuid4(),
            profile=latest.profile,
            build=False,
            queued_run=latest,
        )
        assert ticket is None and reason is not None


class TestPackageNetworkErrors:
    @pytest.mark.parametrize("package", ["anyio==4.13.0", "pytest-django==4.12.0"])
    @pytest.mark.parametrize("phase", ["build", "tests", None])
    def test_download_timeout(self, package: str, phase: str | None) -> None:
        error = RuntimeError(
            f"error: Failed to download `{package}`\n"
            "cause: Request failed after 3 retries\n"
            "cause: Failed to fetch: https://registry.example/packages/file.whl\n"
            "cause: client error (Connect)\n"
            "cause: operation timed out\nfailed to solve: exit code: 2"
        )
        assert transient_infrastructure_error(error, exit_code=1, phase=phase) == (phase == "build")

    @pytest.mark.parametrize("detail", ["out of memory", "OOMKilled", "exit code: 137"])
    def test_memory_failure(self, detail: str) -> None:
        error = RuntimeError(
            "error: Failed to download package\ncause: Failed to fetch: https://registry.example/\n"
            "cause: client error (Connect)\ncause: operation timed out\n"
            f"failed to solve: {detail}"
        )
        assert not transient_infrastructure_error(error, exit_code=1, phase="build")

    def test_arbitrary_output_is_not_download(self) -> None:
        error = RuntimeError("failed to solve: pytest: failed to download: operation timed out")
        assert not transient_infrastructure_error(error, exit_code=1, phase="build")

    @pytest.mark.parametrize(
        "detail", ["HTTP 401", "HTTP 403", "Dockerfile parse error", "not found"]
    )
    def test_permanent_error(self, detail: str) -> None:
        error = RuntimeError(
            f"failed to solve: Failed to download package: operation timed out; {detail}"
        )
        assert not transient_infrastructure_error(error, exit_code=1, phase="build")
