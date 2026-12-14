"""Явные Docker-проверки cgroup и доверенного pytest-помощника."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest

from services.test_container_memory import container_memory
from services.test_pytest_diagnostics import FailureStream, reporter_command, reporter_volume
from tests.test_test_service_pool_live import docker

pytestmark = pytest.mark.skipif(
    os.environ.get("TRACKER_TEST_POOL_LIVE") != "1", reason="Нужен явный запуск Docker-проверки"
)


async def test_real_executor_swap_and_oom_counter() -> None:
    name = "tracker-recovery-oom-" + uuid.uuid4().hex[:12]
    try:
        identity = await docker(
            "run",
            "-d",
            "--name",
            name,
            "--memory=640m",
            "--memory-swap=-1",
            "--network=none",
            "--pids-limit=32",
            "--entrypoint=sh",
            "python:3.12-slim",
            "-c",
            "while [ ! -f /tmp/go ]; do sleep 0.1; done; "
            'python -c "x=bytearray(128*1024*1024)"; sleep 60',
        )
        info = json.loads(await docker("inspect", identity))[0]["HostConfig"]
        assert info["Memory"] == 640 * 1024**2 and info["MemorySwap"] == -1
        assert (await docker("exec", name, "cat", "/sys/fs/cgroup/memory.swap.max")) == "max"
        start = (await container_memory(docker, [identity]))[identity].oom_kills
        assert start is not None
        # Искусственный OOM ограничен только одноразовым диагностическим контейнером.
        await docker("update", "--memory=32m", "--memory-swap=32m", name)
        await docker("exec", name, "touch", "/tmp/go")
        async with asyncio.timeout(30):
            while True:
                current = (await container_memory(docker, [identity]))[identity].oom_kills
                if current is not None and current > start:
                    break
                await asyncio.sleep(0.5)
        assert current == start + 1
    finally:
        await docker("rm", "-f", "-v", name)


async def test_real_compose_readonly_pytest_reporter(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    volumes: dict[str, object] = {}
    volume = await reporter_volume(run, tmp_path, volumes=volumes)
    source = run / "source"
    source.mkdir()
    (source / "test_probe.py").write_text(
        'def test_probe():\n    assert False, "docker early error"\n'
    )
    name = "tracker-recovery-plugin-" + uuid.uuid4().hex[:12]
    manifest = run / "compose.json"
    manifest.write_text(
        json.dumps(
            {
                "volumes": volumes,
                "services": {
                    "app": {
                        "image": "rr21299-fixes-app:local",
                        "entrypoint": [],
                        "network_mode": "none",
                        "working_dir": "/probe",
                        "volumes": [
                            volume,
                            {
                                "type": "bind",
                                "source": str(source),
                                "target": "/probe",
                                "read_only": True,
                            },
                        ],
                    }
                },
            }
        )
    )
    command = reporter_command("/app/.venv/bin/python -m pytest -q -p no:cacheprovider /probe")
    process = await asyncio.create_subprocess_exec(
        "docker",
        "compose",
        "-p",
        name,
        "-f",
        str(manifest),
        "run",
        "--rm",
        "-T",
        "app",
        "sh",
        "-lc",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 60)
        stream = FailureStream()
        stream.feed(output.decode())
        assert process.returncode == 1, output.decode()[-1000:]
        assert stream.count == 1, output.decode()[-4000:]
        assert "docker early error" in stream.failures[0]["traceback"]
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await docker("compose", "-p", name, "-f", str(manifest), "down", "--volumes")
