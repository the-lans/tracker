"""Блокировка живёт столько же, сколько исполнитель, а не его heartbeat."""

import asyncio
import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from services.test_run_lock import execution_lock


class TestRunLock:
    @pytest.mark.parametrize("crash", [False, True])
    def test_process_ownership(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: bool
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        run_id = uuid.uuid4()
        script = textwrap.dedent("""
    import os, sys, uuid
    from services.test_run_lock import execution_lock
    with execution_lock(uuid.UUID(sys.argv[1])) as owned:
        assert owned
        print('locked', flush=True)
        sys.stdin.readline()
        if sys.argv[2] == 'crash':
            os._exit(1)
    """)
        process = subprocess.Popen(
            [sys.executable, "-c", script, str(run_id), "crash" if crash else "normal"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            text=True,
        )
        try:
            assert process.stdout is not None
            assert process.stdout.readline().strip() == "locked"
            with execution_lock(run_id) as owned:
                assert not owned
            process.communicate("exit\n", timeout=10)
            assert process.returncode == (1 if crash else 0)
            with execution_lock(run_id) as owned:
                assert owned
                with execution_lock(run_id) as nested:
                    assert nested
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)

    async def test_nested_call_ownership(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        run_id = uuid.uuid4()
        started, release = asyncio.Event(), asyncio.Event()

        async def sdk_call() -> None:
            with execution_lock(run_id) as owned:
                assert owned
                started.set()
                await release.wait()

        with execution_lock(run_id) as owned:
            assert owned
            child = asyncio.create_task(sdk_call())
            await started.wait()
        try:
            with execution_lock(run_id) as owned:
                assert not owned
        finally:
            release.set()
            await child
        with execution_lock(run_id) as owned:
            assert owned
