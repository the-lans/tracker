"""
Гонки отмены subprocess и ограниченная остановка сбора метрик.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from db.models.test_runs import TestRun as Run
from services import test_run_metrics, test_runs


@pytest.fixture
def subprocess_boundary(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    ready = asyncio.Event()
    create = asyncio.create_subprocess_exec

    async def finished_process(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await create(sys.executable, "-c", "pass", **kwargs)
        await process.wait()
        ready.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", finished_process)
    return ready


class TestDockerCancellation:
    async def test_exited_process_cancellation(self, subprocess_boundary: asyncio.Event) -> None:
        command = asyncio.create_task(test_runs.docker_command("version"))
        await subprocess_boundary.wait()
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command

    async def test_exited_process_timeout(
        self, subprocess_boundary: asyncio.Event, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(test_runs, "DOCKER_COMMAND_TIMEOUT_SECONDS", 0)
        with pytest.raises(TimeoutError):
            await test_runs.docker_command("version")
        assert subprocess_boundary.is_set()

    @pytest.mark.parametrize("cancel", [False, True])
    async def test_reap_timeout_preserves_error(
        self, monkeypatch: pytest.MonkeyPatch, cancel: bool
    ) -> None:
        started = asyncio.Event()
        process = AsyncMock()
        process.pid = 123
        killed: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))

        async def communicate() -> tuple[bytes, bytes]:
            started.set()
            await asyncio.Event().wait()
            return b"", b""

        process.communicate.side_effect = communicate
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
        monkeypatch.setattr(test_runs, "DOCKER_COMMAND_TIMEOUT_SECONDS", 0.02)
        monkeypatch.setattr(test_runs, "LOG_DRAIN_TIMEOUT_SECONDS", 0.01)
        work = asyncio.create_task(test_runs.docker_command("version"))
        await started.wait()
        if cancel:
            work.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await work
        process.communicate.assert_awaited_once()
        assert killed == [(process.pid, signal.SIGKILL)]

    async def test_buffered_output_is_drained(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ready = asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        create = asyncio.create_subprocess_exec

        async def paused_process(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(
                sys.executable,
                "-c",
                "import sys,time; sys.stdout.buffer.write(b'x'*1048576); "
                "sys.stdout.flush(); time.sleep(60)",
                **kwargs,
            )
            processes.append(process)
            assert process.stdout is not None
            async with asyncio.timeout(3):
                while not getattr(process.stdout, "_paused"):
                    await asyncio.sleep(0.001)
            ready.set()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", paused_process)
        work = asyncio.create_task(test_runs.docker_command("version"))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
            assert processes[0].returncode is not None
            assert processes[0].stdout is not None and processes[0].stdout.at_eof()
        finally:
            if not work.done():
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await work
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.communicate()

    @pytest.mark.parametrize("cancel", [False, True])
    @pytest.mark.parametrize("parent_exited", [False, True])
    async def test_process_group_is_stopped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool, parent_exited: bool
    ) -> None:
        ready = asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        children: list[int] = []
        create = asyncio.create_subprocess_exec
        pid_file = tmp_path / "plugin.pid"
        program = (
            "import subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            f"open({str(pid_file)!r},'w').write(str(child.pid)); "
            + ("sys.exit(0)" if parent_exited else "time.sleep(60)")
        )

        async def launch(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(sys.executable, "-c", program, **kwargs)
            processes.append(process)
            async with asyncio.timeout(3):
                while not pid_file.exists() or not pid_file.read_text():
                    await asyncio.sleep(0.001)
                child = int(pid_file.read_text())
                children.append(child)
                if parent_exited:
                    while process.returncode is None:
                        await asyncio.sleep(0.001)
            ready.set()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        monkeypatch.setattr(test_runs, "DOCKER_COMMAND_TIMEOUT_SECONDS", 0.03)
        monkeypatch.setattr(test_runs, "LOG_DRAIN_TIMEOUT_SECONDS", 0.03)
        work = asyncio.create_task(test_runs.docker_command("buildx", "rm", "diagnostic"))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            if cancel:
                work.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                await work
            assert processes[0].returncode is not None
            assert processes[0].stdout is not None and processes[0].stdout.at_eof()
        finally:
            if not work.done():
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await work
            for child in children:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child, signal.SIGKILL)
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.communicate()


class TestSamplingShutdown:
    @pytest.mark.parametrize("failure", [False, True])
    async def test_completed_sampler(self, failure: bool) -> None:
        async def sample() -> None:
            if failure:
                raise RuntimeError("sampling failed")

        pulse = asyncio.create_task(sample())
        await asyncio.sleep(0)
        stopped = asyncio.Event()
        assert await test_run_metrics.stop_sampling(pulse, stopped, run_id=uuid.uuid4())
        assert stopped.is_set() and pulse.done()

    async def test_shutdown_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_sample() -> None:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

        pulse = asyncio.create_task(delayed_sample())
        await started.wait()
        monkeypatch.setattr(test_run_metrics, "SAMPLING_STOP_TIMEOUT_SECONDS", 0.01)
        stopped = asyncio.Event()
        try:
            assert not await test_run_metrics.stop_sampling(pulse, stopped, run_id=uuid.uuid4())
            assert stopped.is_set()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await pulse

    async def test_monitor_preserves_cancel(
        self, subprocess_boundary: asyncio.Event, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monitor = test_run_metrics.TestRunMonitor(
            uuid.uuid4(), test_runs.docker_command, lambda text: text
        )

        async def sample() -> None:
            await test_runs.docker_command("version")

        monkeypatch.setattr(monitor, "_sample", sample)
        pulse = asyncio.create_task(monitor.sample())
        await subprocess_boundary.wait()
        pulse.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pulse
        assert monitor.snapshot.collection_error is None


class TestCommandStop:
    async def test_running_command_is_killed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ready = asyncio.Event()
        stop = asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        create = asyncio.create_subprocess_exec

        async def launch(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(*args, **kwargs)
            processes.append(process)
            return process

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if "ready" in values.get("logs", ""):
                ready.set()

        async def cancelled(run_id: uuid.UUID) -> bool:
            return stop.is_set()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        monkeypatch.setattr(test_runs, "update_run", update)
        monkeypatch.setattr(test_runs, "cancelled", cancelled)
        monkeypatch.setattr(test_runs, "POLL_SECONDS", 0.01)
        run = Run(id=uuid.uuid4(), task_id=uuid.uuid4(), logs="", profile={})
        executor = test_runs.ComposeExecutor(run, tmp_path)
        work = asyncio.create_task(
            executor.command(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    "import time; print('ready'); time.sleep(30)",
                ]
            )
        )
        try:
            await asyncio.wait_for(ready.wait(), 3)
            stop.set()
            with pytest.raises(test_runs.RunCancelled):
                await asyncio.wait_for(work, 3)
            assert processes[0].returncode is not None and processes[0].returncode < 0
        finally:
            if not work.done():
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError, test_runs.RunCancelled):
                    await work
