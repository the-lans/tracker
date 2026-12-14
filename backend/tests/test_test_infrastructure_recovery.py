"""Регрессии сбоев исполнителя: повтор, отчёты и ранняя диагностика pytest."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task
from db.models.test_runs import TestRun as Run
from services import test_runs
from services.test_container_memory import container_memory
from services.test_pytest_diagnostics import FailureStream, reporter_command
from services.test_run_metrics import ExecutorResources
from services.test_run_recovery import transient_infrastructure_error
from services.tracker_pytest_reporter import PREFIX
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_test_runs import configured_task as configured_task

TLS = (
    "failed to solve: failed to fetch anonymous token: "
    'Get "https://auth.docker.io/token": net/http: TLS handshake timeout'
)


@pytest.mark.parametrize(
    "phase,code,text,expected",
    [
        ("build", 1, TLS, True),
        ("build", 1, "#1 layer sha256:ab401fe9\n" + TLS, True),
        ("build", 1, "#1 layer sha256:ab403fe9\n" + TLS, True),
        ("build", 1, "#1 done 0.403s\n" + TLS, True),
        ("build", 1, "#401 fetching metadata\n" + TLS, True),
        ("build", 1, "#1 image myrepo/status403:latest\n" + TLS, True),
        ("build", 1, TLS + " HTTP 401", False),
        ("build", 1, TLS + " HTTP/1.1 403", False),
        ("build", 1, TLS + " HTTP/2 403", False),
        ("build", 1, TLS + " status code:403", False),
        ("build", 1, TLS + " response status=401", False),
        ("build", 1, TLS + " unexpected status from GET request to https://auth/path: 403", False),
        ("build", 1, TLS + " unexpected status from GET request to https://auth/path/403", True),
        (None, 1, TLS, False),
        ("tests", 1, TLS, False),
        ("build", 1, TLS + " 401 unauthorized", False),
        ("build", 1, "Dockerfile parse error: TLS handshake timeout", False),
        ("build", 1, "failed to solve: image not found", False),
    ],
)
def test_build_transport_classification(
    phase: str | None, code: int, text: str, expected: bool
) -> None:
    assert (
        transient_infrastructure_error(RuntimeError(text), exit_code=code, phase=phase) is expected
    )


@pytest.mark.parametrize(
    "start,current,result",
    [(2, 2, False), (2, 3, True), (None, 3, None), (3, None, None), (3, 0, None)],
)
def test_executor_oom_requires_counter_delta(
    start: int | None, current: int | None, result: bool | None
) -> None:
    evidence = ExecutorResources(container_id="a" * 64, oom_kills_start=start)
    evidence.observe(current)
    assert evidence.oom_during_attempt is result


async def test_cgroup_oom_counter_is_read_with_memory() -> None:
    identity = "a" * 64
    docker = AsyncMock(return_value=f"{identity} 100 200 30 4 500 2\n")
    reading = (await container_memory(docker, [identity]))[identity]
    assert reading.oom_kills == 2 and reading.total_bytes == 300
    assert "memory.events" in docker.call_args.args[-3]


def test_failure_stream_is_bounded_and_handles_chunks() -> None:
    stream = FailureStream()
    entry = (
        PREFIX
        + json.dumps(
            {"nodeid": "тест.py::test_error", "when": "call", "traceback": "assert 1 == 2"}
        )
        + "\n"
    )
    for _ in range(12):
        for chunk in (entry[:10], entry[10:30], entry[30:]):
            stream.feed(chunk)
    assert stream.count == 12 and len(stream.failures) == 10
    stream.feed("x" * 100_000 + entry)  # Хвост слишком длинной строки не является событием.
    stream.feed(PREFIX + '{"when":"call"}\n')
    assert stream.count == 12 and not stream.buffer


@pytest.mark.parametrize("missing", ["No such object: app", "No such container: app"])
async def test_cleanup_missing_container_keeps_saved_report_and_records_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    run = Run(id=uuid.uuid4(), profile={"report_paths": ["coverage.xml", "junit.xml"]})
    task = Task(code="RR-TEST")
    monkeypatch.setattr(test_runs, "task_artifacts_dir", lambda _: tmp_path / "artifacts")
    saved = tmp_path / "artifacts" / "test-runs" / str(run.id) / "coverage.xml"
    saved.parent.mkdir(parents=True)
    saved.write_text("saved")
    docker = AsyncMock(side_effect=RuntimeError(missing))
    monkeypatch.setattr(test_runs, "docker_command", docker)
    diagnostics: list[str] = []
    reports = await test_runs.save_reports(
        run, task, tmp_path, container_expected=False, diagnostics=diagnostics
    )
    assert reports == [f"test-runs/{run.id}/coverage.xml"]
    assert len(diagnostics) == 1 and "junit.xml" in diagnostics[0]
    assert docker.await_count == 1
    assert saved.read_text() == "saved"


async def test_cleanup_docker_unavailable_is_not_report_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(id=uuid.uuid4(), profile={"report_paths": ["coverage.xml"]})
    monkeypatch.setattr(test_runs, "task_artifacts_dir", lambda _: tmp_path / "artifacts")
    monkeypatch.setattr(
        test_runs,
        "docker_command",
        AsyncMock(side_effect=RuntimeError("Cannot connect to Docker daemon")),
    )
    with pytest.raises(OSError):
        await test_runs.save_reports(run, Task(code="RR-TEST"), tmp_path, container_expected=False)


async def test_light_recovery_ignores_queue_and_is_idempotent(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task, repository = configured_task
    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    docker = AsyncMock(side_effect=AssertionError("Лёгкий проход не обходит Docker"))
    monkeypatch.setattr(test_runs, "docker_command", docker)
    enqueue = Mock()
    monkeypatch.setattr("tasks.test_runs.cleanup_test_run.delay", enqueue)
    runs = []
    for status in ("running", "queued", "awaiting_limit", "retrying", "preparing"):
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        run.status = status
        run.heartbeat_at = (
            datetime.now(UTC) - timedelta(minutes=5) if status != "preparing" else datetime.now(UTC)
        )
        runs.append(run)
    await db_session.commit()
    await test_runs.recover_stale_runs()
    await test_runs.recover_stale_runs()
    for run in runs:
        await db_session.refresh(run)
    assert [run.status for run in runs] == [
        "ci_error",
        "queued",
        "awaiting_limit",
        "retrying",
        "preparing",
    ]
    enqueue.assert_called_once_with(str(runs[0].id))
    docker.assert_not_called()


@pytest.mark.parametrize("xdist", [False, True])
async def test_actual_pytest_records_failure_before_summary(tmp_path: Path, xdist: bool) -> None:
    if xdist and importlib.util.find_spec("xdist") is None:
        pytest.skip("Опциональная проверка профилей с pytest-xdist")
    (tmp_path / "test_probe.py").write_text(
        'import time\ndef test_failure():\n    assert False, "early diagnostic"\n'
        "def test_wait():\n    time.sleep(60)\n"
    )
    env = dict(os.environ)
    plugin_root = str(Path(test_runs.__file__).parent)
    env["PYTHONPATH"] = plugin_root + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTEST_PLUGINS"] = "tracker_pytest_reporter"
    command = [sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", str(tmp_path)]
    if xdist:
        command.extend(["-n", "1"])
    process = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        cwd=tmp_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stream = FailureStream()
    output = ""
    try:
        async with asyncio.timeout(20):
            assert process.stdout
            while not stream.count:
                line = (await process.stdout.readline()).decode()
                if not line:
                    raise AssertionError(output)
                output += line
                stream.feed(line)
        assert process.returncode is None
        assert stream.count == 1
        assert "test_failure" in stream.failures[0]["nodeid"]
        assert "early diagnostic" in stream.failures[0]["traceback"]
        assert "failed, " not in output
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.communicate(), 10)


def test_reporter_command_preserves_shell_expansion() -> None:
    result = reporter_command("python -m pytest --cov=app")
    assert "${PYTHONPATH:+:$PYTHONPATH}" in result
    assert result.endswith("python -m pytest --cov=app")


@pytest.mark.parametrize(
    "count,oom,refresh_heartbeat", [(2, False, False), (3, True, False), (3, True, True)]
)
async def test_recovery_retains_executor_oom_evidence(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    count: int,
    oom: bool,
    refresh_heartbeat: bool,
) -> None:
    from services import test_container_memory
    from services.test_container_memory import MemoryUsage

    task, repository = configured_task
    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    run = await test_runs.create_run(
        db=db_session,
        task=task,
        repository_id=repository.id,
        check="unit",
        source="manual",
        idempotency_key=uuid.uuid4(),
    )
    run.status = "running"
    run.heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
    identity = "a" * 64
    run.resource_usage = {
        "executor": ExecutorResources(container_id=identity, oom_kills_start=2).model_dump()
    }
    await db_session.commit()

    async def memory(*_args: Any) -> dict[str, MemoryUsage]:
        if refresh_heartbeat:
            await test_runs.update_run(run.id, heartbeat_at=datetime.now(UTC))
        return {identity: MemoryUsage(100, 200, oom_kills=count)}

    monkeypatch.setattr(test_container_memory, "container_memory", memory)
    enqueue = Mock()
    monkeypatch.setattr("tasks.test_runs.cleanup_test_run.delay", enqueue)
    await test_runs.recover_stale_runs()
    await db_session.refresh(run)
    if refresh_heartbeat:
        assert run.status == "running" and not run.termination_reason
        enqueue.assert_not_called()
        return
    assert run.termination_reason == "worker_lost"
    assert run.resource_usage and run.resource_usage["executor"]["oom_during_attempt"] is oom
    assert ("OOM" in (run.error or "")) is oom


@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_lost_report_cleanup_finishes_without_changing_result(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cleanup_failure: bool,
) -> None:
    from services import test_admission, test_service_pool

    task, repository = configured_task
    run = await test_runs.create_run(
        db=db_session,
        task=task,
        repository_id=repository.id,
        check="unit",
        source="manual",
        idempotency_key=uuid.uuid4(),
    )
    run.status = "ci_error"
    run.termination_reason = "report_error"
    run.cleanup_status = "failed"
    run.cleanup_error = "Не удалось сохранить отчёты. Повторите очистку."
    run.profile = {**run.profile, "report_paths": ["coverage.xml"]}
    await db_session.commit()
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path / "run")
    monkeypatch.setattr(test_runs, "task_artifacts_dir", lambda _: tmp_path / "artifacts")

    async def docker(*args: str) -> str:
        if args[0] == "inspect":
            raise RuntimeError("Error: No such object: app")
        return ""

    command = AsyncMock(side_effect=docker)
    monkeypatch.setattr(test_runs, "docker_command", command)
    monkeypatch.setattr(
        test_service_pool,
        "cleanup",
        AsyncMock(
            side_effect=[RuntimeError("Временная ошибка очистки SQL"), None, None]
            if cleanup_failure
            else None,
        ),
    )
    monkeypatch.setattr(test_admission, "mark_cleanup", AsyncMock())
    release = AsyncMock()
    monkeypatch.setattr(test_admission, "release", release)
    if cleanup_failure:
        with pytest.raises(RuntimeError, match="очистки SQL"):
            await test_runs._cleanup_run(run.id, include_agent=False)
        release.assert_not_called()
    await test_runs._cleanup_run(run.id, include_agent=False)
    await db_session.refresh(run)
    assert run.status == "ci_error" and run.termination_reason == "report_error"
    assert run.cleanup_status == "done" and not run.cleanup_error
    assert run.resource_usage and "coverage.xml" in run.resource_usage["report_diagnostics"][0]
    release.assert_awaited_once_with(run.id)
    await test_runs._cleanup_run(run.id, include_agent=False)
    assert len([call for call in command.await_args_list if call.args[0] == "inspect"]) == 1


def test_escaped_secrets_are_redacted_before_diagnostic_parsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services import ci_log_files

    monkeypatch.setattr(ci_log_files, "task_artifacts_dir", lambda _: tmp_path)
    secret = 'пароль"\\secret'
    text = (
        PREFIX
        + json.dumps({"nodeid": "test.py::test_error", "when": "call", "traceback": secret})
        + "\n"
    )
    writer = ci_log_files.LogWriter("RR-TEST", uuid.uuid4(), {"TOKEN": secret})
    stream = FailureStream()
    try:
        for start in range(0, len(text), 5):
            stream.feed(writer.write(text[start : start + 5]))
        stream.feed(writer.write("", final=True))
        assert stream.count == 1 and stream.failures[0]["traceback"] == "***"
    finally:
        writer.close()


async def test_build_failure_retains_phase_after_builder_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services import test_build_cache

    run = Run(
        id=uuid.uuid4(), repository_id=uuid.uuid4(), task_id=uuid.uuid4(), profile={}, logs=""
    )
    monkeypatch.setattr(test_build_cache, "resolve_repos_root", lambda: tmp_path)
    (tmp_path / "compose.json").write_text('{"services":{}}')
    executor = test_runs.ComposeExecutor(run, tmp_path)

    async def command(args: list[str], **_kwargs: Any) -> str:
        if "build" in args:
            raise test_runs.ComposeFailed(1, TLS)
        return ""

    monkeypatch.setattr(executor, "command", command)
    cleanup = AsyncMock(return_value="")
    monkeypatch.setattr(test_runs, "docker_command", cleanup)
    with pytest.raises(test_runs.ComposeFailed) as result:
        await test_runs.build_test_images(executor)
    assert result.value.phase == "build"
    assert transient_infrastructure_error(result.value, exit_code=1, phase=result.value.phase)
    assert cleanup.await_count == 1 and cleanup.call_args.args[:3] == ("buildx", "rm", "--force")


@pytest.mark.parametrize(
    "repeat_failure,denied,expected,attempts",
    [
        (False, False, "passed", 2),
        (True, False, "ci_error", 2),
        (False, True, "ci_error", 1),
    ],
)
async def test_build_network_retry_uses_existing_cleanup_gate(
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    repeat_failure: bool,
    denied: bool,
    expected: str,
    attempts: int,
) -> None:
    from services import test_admission
    from services.test_run_metrics import TestRunMonitor

    task, repository = configured_task
    run = await test_runs.create_run(
        db=db_session,
        task=task,
        repository_id=repository.id,
        check="unit",
        source="agent",
        idempotency_key=uuid.uuid4(),
    )
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
    monkeypatch.setattr(test_runs, "INFRA_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(test_admission, "acquire", AsyncMock(return_value=({"slot": 0}, None)))
    monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
    monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
    command = AsyncMock(return_value="passed")
    monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)
    count = 0

    async def prepare(_executor: Any) -> None:
        nonlocal count
        count += 1
        if count == 1 or repeat_failure:
            error = test_runs.ComposeFailed(1, TLS + (" 401 unauthorized" if denied else ""))
            error.phase = "build"
            raise error

    cleanups = 0

    async def cleanup(*_args: Any, **_kwargs: Any) -> None:
        nonlocal cleanups
        cleanups += 1
        await test_runs.update_run(run.id, cleanup_status="done")

    async def sample(_monitor: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(test_runs, "prepare", prepare)
    monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
    monkeypatch.setattr(TestRunMonitor, "sample", sample)
    await test_runs.execute_run(run.id)
    await db_session.refresh(run)
    assert run.status == expected and count == attempts and cleanups == attempts
    assert len(run.profile.get("infrastructure_attempts", [])) == attempts - 1
    assert command.await_count == (1 if expected == "passed" else 0)


def test_monitor_uses_own_worker_baseline_and_resets_after_recreation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services import test_run_metrics
    from services.test_container_memory import MemoryUsage, TestContainerMemory

    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
    identity = "a" * 64
    monkeypatch.setattr("services.test_run_metrics.socket.gethostname", lambda: identity[:12])
    monitor = test_run_metrics.TestRunMonitor(uuid.uuid4(), AsyncMock(), lambda text: text)

    def observe(count: int | None) -> None:
        monitor._merge_system_memory(
            [
                TestContainerMemory(
                    identity, "worker", "worker", MemoryUsage(100, 200, oom_kills=count)
                ),
                TestContainerMemory(
                    "b" * 64, "other-worker", "worker", MemoryUsage(100, 0, oom_kills=99)
                ),
            ]
        )

    observe(2)
    assert monitor.snapshot.executor and monitor.snapshot.executor.oom_during_attempt is False
    observe(3)
    assert monitor.snapshot.executor.oom_during_attempt is True
    identity = "c" * 64
    observe(0)
    assert monitor.snapshot.executor.container_id == identity
    assert monitor.snapshot.executor.oom_during_attempt is False
