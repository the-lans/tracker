"""
Ограниченный запуск команд с остановкой потомков и дочитыванием каналов.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal

from app_logging.config import get_logger

logger = get_logger("test_runs")


async def capture_command(
    args: list[str], *, timeout: float, drain_timeout: float
) -> tuple[bytes, bytes, int]:
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    communication = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        try:
            await asyncio.wait_for(communication, drain_timeout)
        except (TimeoutError, OSError):
            logger.warning("test_process_reap_timeout", pid=process.pid)
        raise
    assert process.returncode is not None
    return stdout, stderr, process.returncode
