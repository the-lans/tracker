"""
Три конкурирующие передачи агент → Docker-команда в общем бюджете.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from services import disk_monitor
from services import test_admission as admission
from services import test_service_pool as pool
from services.test_resources import MIB
from services.test_runs import docker_command
from tests.disk_support import sample

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("TRACKER_TEST_RUN_LIVE") != "1", reason="Нужен явный Docker-прогон"
    ),
    pytest.mark.usefixtures("isolated_disk_roots"),
]


class TestLiveAdmission:
    async def test_competing_requests(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Здесь проверяются реальные резервы памяти и передача слотов.
        # Достаточный диск — предусловие; отказы по диску проверяются отдельно.
        monkeypatch.setattr(disk_monitor, "sample_filesystems", lambda: ([sample(30)], []))
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setenv("TRACKER_TEST_POOL_NAME", "tracker-admission-" + uuid.uuid4().hex[:8])
        image = os.environ.get("TRACKER_TEST_RUN_IMAGE", "tracker-runner-python:latest")
        profile: dict[str, Any] = {
            "memory_history": {"estimates": {"build": {"memory": 1000 * MIB, "source": "history"}}},
            "shared_services": False,
        }
        policy = admission.Policy()
        requests = [uuid.uuid4() for _ in range(3)]
        metrics: list[dict[str, str | int | float]] = []

        async def execute(request: uuid.UUID) -> None:
            started = time.monotonic()
            containers: list[str] = []
            async with asyncio.timeout(90):
                while True:
                    ticket, reason = await admission.acquire(
                        docker=docker_command,
                        run_id=request,
                        profile={**profile, "_agent": True},
                        build=True,
                        limits=policy,
                    )
                    if ticket:
                        break
                    await asyncio.sleep(0.5)
                admitted = time.monotonic()
                try:
                    agent = (
                        await docker_command(
                            "run",
                            "-d",
                            "--label",
                            f"tracker.test_agent={request}",
                            "--entrypoint",
                            "python",
                            image,
                            "-c",
                            "import time; time.sleep(120)",
                        )
                    ).strip()
                    containers.append(agent)
                    handed, reason = await admission.acquire(
                        docker=docker_command,
                        run_id=request,
                        profile=profile,
                        build=True,
                        limits=policy,
                    )
                    assert handed and handed["kind"] == "run", reason
                    app = (
                        await docker_command(
                            "run",
                            "-d",
                            "--name",
                            "tracker-check-" + request.hex + "-run",
                            "--label",
                            f"tracker.test_run={request}",
                            "--entrypoint",
                            "python",
                            image,
                            "-c",
                            "import time; data=bytearray(8*1024*1024); time.sleep(5)",
                        )
                    ).strip()
                    containers.append(app)
                    await asyncio.sleep(0.5)
                    memory = await admission.container_memory(docker_command, [app])
                    assert app in memory and memory[app] > 0
                    assert (await docker_command("wait", app)).strip() == "0"
                    metrics.append(
                        {
                            "run": str(request),
                            "queue_seconds": round(admitted - started, 2),
                            "execution_seconds": round(time.monotonic() - admitted, 2),
                            "sample_ram_swap_mib": round(memory[app] / MIB, 2),
                            "reservation_mib": handed["memory"] // MIB,
                        }
                    )
                finally:
                    if containers:
                        await docker_command("rm", "-f", *containers)
                    await admission.release(request)

        async with asyncio.TaskGroup() as group:
            for request in requests:
                group.create_task(execute(request))
        assert pool.read_json(pool.root() / "tickets.json") == {}
        print(json.dumps(metrics))
