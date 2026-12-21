"""
Настоящий изолированный Celery-воркер сквозных проверок с точечными сбоями.
"""

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

from db.models.test_runs import TestRun
from db.session import async_session_factory
from services import disk_monitor, test_runs
from services.test_run_metrics import RunResources
from services.test_run_metrics import TestRunMonitor as Monitor
from services.test_run_results import ExecutionResult
from tasks.celery_app import celery_app
from tests.disk_support import sample


# Эти сценарии проверяют выполнение и очистку, а не свободное место компьютера.
# Проверки допуска при нехватке диска находятся в test_disk_cleanup/test_test_admission.
def sample_test_filesystems(
    paths: list[Path] | None = None,
) -> tuple[list[disk_monitor.FilesystemSample], list[str]]:
    return [sample(30)], []


disk_monitor.sample_filesystems = sample_test_filesystems

queue = os.environ["TRACKER_STABILITY_QUEUE"]
celery_app.conf.task_routes = {
    "execute_test_run": {"queue": queue},
    "cleanup_test_run": {"queue": queue},
}
original_store = test_runs._store_execution_result
original_reports = test_runs.save_reports
original_finish = Monitor.finish
original_cleanup = test_runs._locked_cleanup_run
original_budget = test_runs._finalization_seconds
original_isolated_config = test_runs.isolated_config
failed_reports: set[uuid.UUID] = set()
delayed_diagnostics: set[uuid.UUID] = set()


async def isolated_config(*args: Any, **kwargs: Any) -> dict[str, Any]:
    config = await original_isolated_config(*args, **kwargs)
    # Только стенд сквозных тестов: не зависит от свободных автоматических
    # подсетей Docker Desktop и не использует сети других проектов.
    if subnet := os.environ.get("TRACKER_STABILITY_SUBNET"):
        for network in config["networks"].values():
            network["ipam"] = {"config": [{"subnet": subnet}]}
            network["internal"] = True
    return config


async def store(
    run: TestRun,
    result: ExecutionResult,
    *,
    initial: bool = False,
    log_artifact: str | None = None,
    extra_values: dict[str, Any] | None = None,
) -> None:
    await original_store(
        run, result, initial=initial, log_artifact=log_artifact, extra_values=extra_values
    )
    marker = Path(os.environ["TRACKER_REPOS_ROOT"]) / "worker-crashed-once"
    if initial and run.check == "worker_lost" and not marker.exists():
        marker.touch()
        os._exit(73)


async def reports(*args: Any, **kwargs: Any) -> list[str]:
    run = args[0]
    if isinstance(run, TestRun) and run.check == "report_error" and run.id not in failed_reports:
        failed_reports.add(run.id)
        raise OSError("Контрольный сбой сохранения отчёта")
    return await original_reports(*args, **kwargs)


async def finish(monitor: Monitor, *, failed: bool) -> RunResources:
    async with async_session_factory() as db:
        run = await db.get(TestRun, monitor.run_id)
    if run is not None and run.check == "diagnostics_timeout" and run.id not in delayed_diagnostics:
        delayed_diagnostics.add(run.id)
        await asyncio.Event().wait()
    if run is not None and run.check == "metrics_error":
        raise RuntimeError("Контрольный сбой метрик")
    return await original_finish(monitor, failed=failed)


async def cleanup(run_id: uuid.UUID, *, include_agent: bool, reschedule_retries: bool) -> None:
    async with async_session_factory() as db:
        run = await db.get(TestRun, run_id)
    if run is not None and run.check == "cleanup_delay":
        await asyncio.sleep(0.3)
    await original_cleanup(
        run_id, include_agent=include_agent, reschedule_retries=reschedule_retries
    )


def budget(run: TestRun) -> int | float:
    if run.check == "diagnostics_timeout" and not run.execution_result:
        return 0.3
    return original_budget(run)


if __name__ == "__main__":
    test_runs.isolated_config = isolated_config
    test_runs._store_execution_result = store
    test_runs.save_reports = reports
    test_runs._locked_cleanup_run = cleanup
    setattr(test_runs, "_finalization_seconds", budget)
    setattr(Monitor, "finish", finish)
    celery_app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--concurrency=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "-Q",
            queue,
            "-n",
            queue,
            "-l",
            "WARNING",
        ]
    )
