"""
Контракты профиля, повторные запросы и изоляция Compose-прогонов.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from claude_agent_sdk import create_sdk_mcp_server

from api.schemas.test_runs import TestProfile as Profile
from db.models.enums import RepositoryRole
from db.models.repositories import Repository
from db.models.tasks import Task, TaskRepository
from db.models.test_runs import TestRun
from services import session_test_environment, test_admission, test_agent, test_runs
from services import test_service_pool as pool
from services.ci_turn_gate import reservation_key, reservations
from services.distributed_lock import lock_key
from services.errors import ConflictError, ValidationError
from services.test_profile import detect_directory
from services.test_run_metrics import ContainerResources, RunResources, TestRunMonitor
from services.tracker_pytest_reporter import START_PREFIX, SUMMARY_PREFIX
from tasks import test_runs as jobs
from tasks.test_runs import cleanup_test_run
from tests.factories import make_task
from tests.test_plan_mode import _non_closing_session_factory

if TYPE_CHECKING:
    from httpx import AsyncClient
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from db.models.users import User


@pytest.fixture
async def configured_task(
    db_session: AsyncSession,
    current_user: User,
) -> tuple[Task, Repository]:
    repository = Repository(
        name=f"checks-{uuid.uuid4().hex[:8]}",
        git_url="https://example.com/checks.git",
        test_profile=Profile(
            commands={"unit": "sh scripts/unit.sh"}, failure_exit_codes={"unit": [1]}
        ).model_dump(),
    )
    db_session.add(repository)
    await db_session.flush()
    task = await make_task(db_session, created_by=current_user.id)
    db_session.add(
        TaskRepository(
            task_id=task.id,
            repository_id=repository.id,
            role=RepositoryRole.READ_WRITE,
            branch_name="checks",
            base_branch="main",
        )
    )
    await db_session.commit()
    return task, repository


class TestRunOrdering:
    @pytest.mark.parametrize("insert_order", [(1, 2, 3), (3, 2, 1)])
    async def test_newest_first_and_stable_on_updates(
        self,
        configured_task: tuple[Task, Repository],
        authed_client: AsyncClient,
        db_session: AsyncSession,
        insert_order: tuple[int, ...],
    ) -> None:
        task, repository = configured_task
        created = datetime(2026, 12, 19, tzinfo=UTC)
        runs = {
            number: TestRun(
                id=uuid.UUID(int=number),
                task_id=task.id,
                repository_id=repository.id,
                idempotency_key=uuid.uuid4(),
                check="unit",
                source="manual",
                profile={},
                repository_name=repository.name,
                created_at=created + timedelta(hours=number > 1),
            )
            for number in insert_order
        }
        db_session.add_all(runs.values())
        await db_session.commit()
        path = f"/tasks/{task.id}/test-runs"
        expected = [str(runs[number].id) for number in (3, 2, 1)]
        before = await authed_client.get(path)
        assert before.status_code == 200
        assert [row["id"] for row in before.json()] == expected

        runs[2].status = "running"
        runs[2].started_at = created + timedelta(hours=10)
        runs[1].status = "passed"
        runs[1].started_at = created + timedelta(hours=11)
        runs[1].finished_at = created + timedelta(hours=12)
        await db_session.commit()
        after = await authed_client.get(path)
        assert after.status_code == 200
        assert [row["id"] for row in after.json()] == expected
        assert after.json()[1]["status"] == "running"


class TestManualRuns:
    async def test_manual_retry_preserves_run(
        self,
        configured_task: tuple[Task, Repository],
        authed_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("tasks.test_runs.execute_test_run.delay", lambda _: None)
        task, repository = configured_task
        body = {
            "repository_id": str(repository.id),
            "check": "unit",
            "scope": "targeted",
            "idempotency_key": str(uuid.uuid4()),
        }
        first = await authed_client.post(f"/tasks/{task.id}/test-runs", json=body)
        second = await authed_client.post(f"/tasks/{task.id}/test-runs", json=body)
        assert first.status_code == second.status_code == 201
        assert first.json()["id"] == second.json()["id"]
        runs = await authed_client.get(f"/tasks/{task.id}/test-runs")
        assert len(runs.json()) == 1
        body["check"] = "integration"
        conflict = await authed_client.post(f"/tasks/{task.id}/test-runs", json=body)
        assert conflict.status_code == 409

    async def test_stop_requests_cancellation(
        self,
        configured_task: tuple[Task, Repository],
        authed_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("tasks.test_runs.execute_test_run.delay", lambda _: None)
        task, repository = configured_task
        created = await authed_client.post(
            f"/tasks/{task.id}/test-runs",
            json={
                "repository_id": str(repository.id),
                "check": "unit",
            },
        )
        path = f"/tasks/{task.id}/test-runs/{created.json()['id']}"
        assert created.json()["cancel_requested"] is False
        stopped = await authed_client.post(path + "/stop")
        assert stopped.status_code == 200 and stopped.json()["cancel_requested"] is True
        repeated = await authed_client.post(path + "/stop")
        assert repeated.status_code == 200 and repeated.json()["cancel_requested"] is True
        assert (await authed_client.get(path)).json()["cancel_requested"] is True
        assert (await authed_client.post(path + "/cleanup")).status_code == 409

    async def test_foreign_task_hidden(
        self,
        configured_task: tuple[Task, Repository],
        authed_client: AsyncClient,
        db_session: AsyncSession,
    ) -> None:
        foreign = await make_task(db_session)
        await db_session.commit()
        result = await authed_client.get(f"/tasks/{foreign.id}/test-runs")
        assert result.status_code == 404

    async def test_unlinked_repository_rejected(
        self,
        configured_task: tuple[Task, Repository],
        authed_client: AsyncClient,
    ) -> None:
        task, _ = configured_task
        result = await authed_client.post(
            f"/tasks/{task.id}/test-runs",
            json={
                "repository_id": str(uuid.uuid4()),
                "check": "unit",
            },
        )
        assert result.status_code == 404

    async def test_idempotency_conflict(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
    ) -> None:
        task, repository = configured_task
        key = uuid.uuid4()
        await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=key,
        )
        with pytest.raises(ConflictError):
            await test_runs.create_run(
                db=db_session,
                task=task,
                repository_id=uuid.uuid4(),
                check="unit",
                source="manual",
                idempotency_key=key,
            )


class TestProfiles:
    @pytest.mark.parametrize("filename", ["../compose.yml", "/etc/compose.yml"])
    def test_profile_paths_stay_inside_repository(self, filename: str) -> None:
        with pytest.raises(ValueError):
            Profile(compose_files=[filename])

    def test_detect_uses_project_commands(self, tmp_path: Path) -> None:
        (tmp_path / "compose.yml").write_text("services:\n  app:\n    image: example\n")
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts/unittests.sh").write_text("echo test")
        profile = detect_directory(tmp_path)
        assert profile.commands == {"unit": "sh /app/scripts/unittests.sh"}
        assert profile.compose_files == ["compose.yml"]
        assert profile.service == "app"


class TestComposeIsolation:
    async def test_compose_resources_are_isolated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        run_id = uuid.uuid4()
        result = await test_runs.isolated_config(
            {
                "services": {
                    "app": {
                        "image": "app",
                        "ports": ["8000:8000"],
                        "container_name": "shared",
                        "volumes": [
                            {"type": "bind", "source": str(tmp_path / "tmp"), "target": "/data"}
                        ],
                    },
                    "db": {
                        "image": "postgres:16",
                        "volumes": [{"type": "volume", "source": "database", "target": "/data"}],
                    },
                },
                "volumes": {"database": {"name": "shared-database"}},
                "networks": {"default": {"name": "shared-network"}},
            },
            snapshot=tmp_path,
            run_id=run_id,
        )
        assert "ports" not in result["services"]["app"]
        assert "container_name" not in result["services"]["app"]
        assert result["volumes"]["database"]["name"].startswith(test_runs.project_name(run_id))
        assert result["networks"]["default"]["name"].startswith(test_runs.project_name(run_id))
        assert "healthcheck" in result["services"]["db"]
        assert result["services"]["app"]["labels"]["tracker.test_run"] == str(run_id)

    @pytest.mark.parametrize("resource", ["volumes", "networks"])
    async def test_external_resources_rejected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        resource: str,
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        with pytest.raises(ValidationError):
            await test_runs.isolated_config(
                {"services": {"app": {}}, resource: {"shared": {"external": True}}},
                snapshot=tmp_path,
                run_id=uuid.uuid4(),
            )

    async def test_snapshot_mount_cannot_escape(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        with pytest.raises(ValidationError):
            await test_runs.isolated_config(
                {
                    "services": {
                        "app": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/var/run/docker.sock",
                                    "target": "/socket",
                                },
                            ]
                        }
                    },
                },
                snapshot=tmp_path,
                run_id=uuid.uuid4(),
            )

    @pytest.mark.parametrize(
        "field,value",
        [
            ("volumes_from", ["container:foreign"]),
            ("pid", "host"),
            ("ipc", "host"),
            ("cap_add", ["SYS_ADMIN"]),
            ("use_api_socket", True),
        ],
    )
    async def test_compose_cannot_inherit_host_access(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        field: str,
        value: Any,
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        with pytest.raises(ValidationError):
            await test_runs.isolated_config(
                {"services": {"app": {"image": "redis:8-alpine", field: value}}},
                snapshot=tmp_path,
                run_id=uuid.uuid4(),
            )

    async def test_compose_keeps_resource_limits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        resources = {"limits": {"cpus": "1", "memory": "512M"}}
        config = await test_runs.isolated_config(
            {
                "services": {"app": {"deploy": {"resources": resources, "replicas": 10}}},
            },
            snapshot=tmp_path,
            run_id=uuid.uuid4(),
        )
        assert config["services"]["app"]["deploy"] == {"resources": resources}

    @pytest.mark.parametrize("legacy_profile", [False, True])
    async def test_prepare_preserves_compose_dollar_escaping(
        self,
        repos_root: Path,
        monkeypatch: pytest.MonkeyPatch,
        legacy_profile: bool,
    ) -> None:

        directory = repos_root / "task" / ".tracker-test-runs" / str(uuid.uuid4())
        directory.mkdir(parents=True)
        repo = repos_root / "task" / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "compose.yml").write_text("services: {}")
        run = TestRun(
            id=uuid.uuid4(),
            repository_name="repo",
            logs="",
            profile=Profile(commands={"unit": "true"}).model_dump(),
        )
        if legacy_profile:
            run.profile = {**run.profile, "ci_agent_execution_requested": True}
        executor = test_runs.ComposeExecutor(run, directory)
        original = ["sh", "-c", "echo $$HOSTNAME"]

        async def command(args: list[str], *, capture: bool = False) -> str:
            if capture:
                return json.dumps(
                    {"services": {"app": {"image": "redis:8-alpine", "command": original}}}
                )
            return ""

        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(executor, "command", command)
        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        await test_runs.prepare(executor)
        manifest = json.loads((directory / "compose.json").read_text())
        assert manifest["services"]["app"]["command"] == original


class TestAgentChecks:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import AsyncMock

        monkeypatch.setattr(
            "services.test_admission.acquire", AsyncMock(return_value=({"slot": 0}, None))
        )
        monkeypatch.setattr("services.test_admission.release", AsyncMock())

    async def test_cancel_holds_environment_lock(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, _ = configured_task
        tools: dict[str, Any] = {}
        entered = asyncio.Event()
        release = threading.Event()
        cleaned: list[uuid.UUID] = []
        loop = asyncio.get_running_loop()

        def capture(**kwargs: Any) -> Any:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        def prepare(task_id: uuid.UUID, services: str, **kwargs: Any) -> dict[str, Any]:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
            raise session_test_environment.EnvironmentError("cancelled")

        monkeypatch.setattr(test_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(session_test_environment, "prepare_environment", prepare)
        monkeypatch.setattr(session_test_environment, "cleanup_environment", cleaned.append)
        await test_agent.build_test_tools(task)
        work = asyncio.create_task(tools["prepare_environment"].handler({"services": "mysql"}))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            work.cancel()
            await asyncio.sleep(0)
            result = await tools["cleanup_environment"].handler({})
            assert result["is_error"], result
            assert cleaned == []
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
        result = await tools["cleanup_environment"].handler({})
        assert not result["is_error"], result
        assert cleaned == [task.id]

    async def test_environment_scope(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, _ = configured_task
        tools: dict[str, Any] = {}
        prepared: list[tuple[uuid.UUID, str]] = []

        def capture(**kwargs: Any) -> Any:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        async def prepare(task_id: uuid.UUID, services: str) -> dict[str, Any]:
            prepared.append((task_id, services))
            return {"services": services}

        monkeypatch.setattr(test_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(test_agent, "run_environment_operation", prepare)
        monkeypatch.setattr(
            test_agent,
            "async_session_factory",
            _non_closing_session_factory(db_session),
        )
        await test_agent.build_test_tools(task)
        result = await tools["prepare_environment"].handler(
            {"services": "mysql", "task_id": str(uuid.uuid4())},
        )
        assert not result["is_error"], result
        assert prepared == [(task.id, "mysql")]

    async def test_mcp_scopes_runs_to_task(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        task, repository = configured_task
        tools: dict[str, Any] = {}

        def capture(**kwargs: Any) -> Any:
            tools.update({item.name: item for item in kwargs["tools"]})
            return create_sdk_mcp_server(**kwargs)

        monkeypatch.setattr(test_agent, "create_sdk_mcp_server", capture)
        monkeypatch.setattr(
            test_agent,
            "async_session_factory",
            _non_closing_session_factory(db_session),
        )
        monkeypatch.setattr("tasks.test_runs.execute_test_run.delay", lambda _: None)
        await test_agent.build_test_tools(task)
        result = await tools["run_check"].handler(
            {
                "repository_id": str(repository.id),
                "check": "unit",
                "scope": "targeted",
                "idempotency_key": str(uuid.uuid4()),
            }
        )
        assert not result.get("is_error"), result
        run_id = json.loads(result["content"][0]["text"])["id"]
        run = await db_session.get(TestRun, uuid.UUID(run_id))
        assert run is not None
        run.logs = "Большой лог 🔥\n" * 100_000
        await db_session.commit()
        result = await tools["get_check_result"].handler({"run_id": run_id})
        payload = json.loads(result["content"][0]["text"])
        assert payload["logs_truncated"] and payload["id"] == run_id
        page_args = {"run_id": run_id, "offset": "0", "limit": "100", "version": ""}
        page = await tools["read_check_log"].handler(page_args)
        assert not page["is_error"]
        other = await make_task(db_session)
        await db_session.commit()
        await test_agent.build_test_tools(other)
        page = await tools["read_check_log"].handler(page_args)
        assert page["is_error"]
        result = await tools["get_check_result"].handler({"run_id": run_id})
        assert result["is_error"]

    @pytest.mark.parametrize(
        "profile",
        [
            None,
            {
                "commands": {
                    "unit": "echo unit",
                    "lint": "echo lint",
                    "integration": "echo integration",
                }
            },
        ],
    )
    async def test_full_ci_uses_available_runner_without_model_probe(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        profile: dict[str, Any] | None,
    ) -> None:
        task, repository = configured_task
        repository.test_profile = profile
        await db_session.commit()

        async def unavailable(_owner: uuid.UUID) -> None:
            raise AssertionError("GitLab не должен вызывать LLM-агента")

        monkeypatch.setattr(test_agent, "ci_agent_route", unavailable)
        dispatched: list[TestRun] = []
        monkeypatch.setattr(test_agent, "dispatch_test", dispatched.append)
        if profile is None:
            with pytest.raises(ValidationError, match="полного локального"):
                await test_agent.create_ci_runs(
                    db_session, task=task, repository_id=repository.id, key=uuid.uuid4()
                )
            assert dispatched == []
        else:
            results = await test_agent.create_ci_runs(
                db_session, task=task, repository_id=repository.id, key=uuid.uuid4()
            )
            assert len(results) == 2
            assert {run.check for run in dispatched} == {"unit_lint", "integration"}
            assert all(run.provider == "tracker" for run in dispatched)

    async def test_ci_reservations_exclude_current_agent(self, redis_client: Redis) -> None:

        owner, run, other, account = (uuid.uuid4() for _ in range(4))
        keys = [reservation_key(owner, run), reservation_key(owner, other)]
        try:
            for key in keys:
                await redis_client.set(key, str(account), ex=120)
            assert await reservations(redis_client, owner) == {account: 2}
            assert await reservations(redis_client, owner, exclude=run) == {account: 1}
        finally:
            await redis_client.delete(*keys)


class TestRunCleanup:
    async def test_report_transport_error_is_not_missing_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        run = TestRun(id=uuid.uuid4(), profile={"report_paths": ["report.xml"]})
        task = Task(code="RR-REPORT")
        monkeypatch.setattr(test_runs, "task_artifacts_dir", lambda _: tmp_path / "artifacts")

        async def docker(*args: str) -> str:
            if args[0] == "inspect":
                return "/app"
            raise RuntimeError("Docker transport connection lost")

        monkeypatch.setattr(test_runs, "docker_command", docker)
        with pytest.raises(OSError, match="report.xml"):
            await test_runs.save_reports(run, task, tmp_path / "run")

    async def test_cleanup_removes_crashed_agent_directory(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:

        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        run.status = "passed"
        await db_session.commit()
        monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "sessions"))
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        directory = tmp_path / "sessions" / task.code / "test-agents" / str(run.id)
        directory.mkdir(parents=True)
        (directory / "history").write_text("session")
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )

        async def docker(*args: str) -> str:
            return ""

        monkeypatch.setattr(test_runs, "docker_command", docker)
        await test_runs.cleanup_run(run.id)
        assert not directory.exists()
        await db_session.refresh(run)
        assert run.cleanup_status == "done"

    async def test_recovery_continues_after_resource_disappears(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        calls: list[tuple[str, ...]] = []

        async def docker(*args: str) -> str:
            calls.append(args)
            if args[0] == "inspect":
                raise RuntimeError("No such object")
            return "gone" if args[0] == "ps" else ""

        monkeypatch.setattr(test_runs, "docker_command", docker)
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        await test_runs.recover_runs()
        assert any(call[0] == "image" for call in calls)


class TestBuildOptionsIsolation:
    @pytest.mark.parametrize(
        "option,value",
        [
            ("cache_to", ["type=local,dest=/tmp/outside"]),
            ("cache_from", ["type=local,src=/app/private"]),
            ("tags", ["postgres:15"]),
            ("outputs", ["type=local,dest=/app"]),
        ],
    )
    async def test_rejects_build_export_and_external_cache(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        option: str,
        value: list[str],
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        with pytest.raises(ValidationError, match="Сборка тестов"):
            await test_runs.isolated_config(
                {"services": {"app": {"build": {"context": str(tmp_path), option: value}}}},
                snapshot=tmp_path,
                run_id=uuid.uuid4(),
            )

    async def test_preserves_standard_build_options(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(test_runs, "resolve_root_mount", mount)
        result = await test_runs.isolated_config(
            {
                "services": {
                    "app": {
                        "build": {
                            "context": str(tmp_path),
                            "args": {"VERSION": "test"},
                            "target": "tests",
                        }
                    }
                }
            },
            snapshot=tmp_path,
            run_id=uuid.uuid4(),
        )
        assert result["services"]["app"]["build"]["target"] == "tests"
        assert result["services"]["app"]["build"]["args"] == {"VERSION": "test"}


class TestCiSessionAccount:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Эти сценарии проверяют итог/диагностику, допуск проверяется отдельно.
        monkeypatch.setattr(
            test_admission,
            "acquire",
            AsyncMock(
                return_value=(
                    {"slot": 0, "memory": 768 * 1024 * 1024, "stage": "run"},
                    None,
                )
            ),
        )

    @pytest.mark.parametrize(
        "final_status,summary_fails,wait_for_limit",
        [
            (status, summary, wait)
            for status in ("passed", "failed", "ci_error")
            for summary in (False, True, "cancel")
            for wait in (False, True)
        ]
        + [("queued", False, False)],
    )
    async def test_route_is_pinned_until_session_disconnect(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        wait_for_limit: bool,
        summary_fails: bool | str,
        final_status: str,
    ) -> None:
        from types import SimpleNamespace

        from db.models.enums import ReasoningEffort
        from services.ci_turn_gate import gate_key
        from services.llm_routing import TurnRoute, read_route
        from tests.fakes import make_result_message

        task, repository = configured_task
        assert repository.test_profile is not None
        repository.test_profile["commands"]["lint"] = "echo lint"
        await db_session.commit()
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="ci-agent",
            idempotency_key=uuid.uuid4(),
        )
        route = TurnRoute(
            account_id=uuid.uuid4(),
            prefix="pinned",
            model="first-model",
            effort=ReasoningEffort.HIGH,
            provider_effort=ReasoningEffort.HIGH,
        )
        selections: list[tuple[uuid.UUID, uuid.UUID | None]] = []
        tools: list[Any] = []
        disconnected = False

        async def select(owner: uuid.UUID, *, run_id: uuid.UUID | None = None) -> TurnRoute:
            selections.append((owner, run_id))
            if wait_for_limit and len(selections) == 1:
                from datetime import UTC, datetime

                raise test_agent.CiLimitWaitError(datetime.now(UTC))
            assert run_id is not None
            await redis_client.set(reservation_key(owner, run_id), str(route.account_id), ex=120)
            return route

        async def cli_env(**kwargs: Any) -> dict[str, str]:
            return {
                "TRACKER_SESSION_DOCKER_SPEC": json.dumps(
                    {"docker_args": ["--memory=4g", "--cpus=2.0"]}
                )
            }

        def server(**kwargs: Any) -> dict[str, Any]:
            tools.extend(kwargs["tools"])
            return {}

        async def execute(run_id: uuid.UUID) -> None:
            await test_runs.update_run(run_id, status=final_status)
            if final_status == "queued":
                await test_runs.update_run(run_id, cleanup_status="done")

        async def cleanup(run_id: uuid.UUID, *, reschedule_retries: bool = True) -> None:
            await db_session.refresh(run)
            assert disconnected, run.error
            assert reschedule_retries == (final_status != "queued")
            if final_status == "queued":
                assert (
                    run.cleanup_status == "pending"
                )  # Прежнее done больше не подтверждает очистку.
            await test_runs.update_run(run_id, cleanup_status="done")

        class Client:
            def __init__(self, *, options: Any, prompt_texts: dict[str, str] | None = None) -> None:
                assert options.permission_mode == "default"
                assert options.tools == []
                assert options.allowed_tools == ["mcp__tracker-tests__execute"]
                args = json.loads(options.cli_env["TRACKER_SESSION_DOCKER_SPEC"])["docker_args"]
                assert "--memory=536870912" in args
                assert "--memory-swap=536870912" in args
                assert "--cpus=0.5" in args
                assert "--memory=4g" not in args and "--cpus=2.0" not in args

            async def connect(self) -> None:
                pass

            async def query(self, prompt: str) -> None:
                assert await read_route(redis_client, run.id) == route
                assert await redis_client.get(reservation_key(task.created_by, run.id))
                assert not await redis_client.exists(gate_key(run.id))
                await tools[0].handler({})
                # Настройки поменялись после выполнения тестов, до итогового ответа.
                from db.models.users import User

                owner = await db_session.get(User, task.created_by)
                assert owner is not None
                owner.ci_agent_model = "new-model"
                owner.llm_switch_threshold_5h_pct = 1
                await db_session.commit()
                assert await read_route(redis_client, run.id) == route

            async def receive_response(self) -> AsyncIterator[Any]:
                if summary_fails == "cancel":
                    raise asyncio.CancelledError
                if summary_fails:
                    raise RuntimeError("Summary unavailable")
                yield make_result_message()

            async def disconnect(self) -> None:
                nonlocal disconnected
                assert await redis_client.get(reservation_key(task.created_by, run.id))
                disconnected = True

            async def interrupt(self) -> None:
                pass

        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if set(values) != {"heartbeat_at"}:
                await test_runs.update_run(run_id, **values)

        monkeypatch.setattr(test_agent, "update_run", update)
        monkeypatch.setattr(test_agent, "ci_agent_route", select)
        monkeypatch.setattr(test_agent, "session_config_dir", lambda _: tmp_path)
        monkeypatch.setattr(test_agent, "build_session_cli_env", cli_env)
        monkeypatch.setattr(
            test_agent, "build_claude_agent_options", lambda **kw: SimpleNamespace(**kw)
        )
        monkeypatch.setattr(test_agent, "create_sdk_mcp_server", server)
        monkeypatch.setattr(test_agent, "TrackerSdkClient", Client)
        monkeypatch.setattr(test_agent, "execute_run", execute)
        monkeypatch.setattr(test_agent, "cleanup_run", cleanup)

        async def not_cancelled(_run_id: uuid.UUID) -> bool:
            return False

        monkeypatch.setattr(test_agent, "cancelled", not_cancelled)
        await redis_client.set(gate_key(run.id), "1")

        async def invoke(*, expect_cancel: bool) -> None:
            if expect_cancel:
                with pytest.raises(asyncio.CancelledError):
                    await test_agent.execute_ci_agent(run.id)
            else:
                await test_agent.execute_ci_agent(run.id)

        await invoke(expect_cancel=summary_fails == "cancel" and not wait_for_limit)
        if wait_for_limit:
            await db_session.refresh(run)
            assert run.status == "awaiting_limit"
            assert not disconnected
            assert not (tmp_path / "test-agents" / str(run.id)).exists()
            await invoke(expect_cancel=summary_fails == "cancel")
        assert selections == [(task.created_by, run.id)] * (2 if wait_for_limit else 1)
        assert disconnected
        assert not await redis_client.exists(reservation_key(task.created_by, run.id))
        await db_session.refresh(run)
        assert run.status == final_status
        assert bool(run.summary_error) == bool(summary_fails)
        assert bool(run.summary) == (not summary_fails and final_status != "queued")
        if final_status == "queued":
            assert run.profile["ci_agent_execution_requested"]
            assert run.termination_reason == "resource_wait"
        assert run.cleanup_status == "done"

    async def test_cancel_while_waiting_does_not_start_session(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        task, repository = configured_task
        assert repository.test_profile is not None
        repository.test_profile["commands"]["lint"] = "echo lint"
        await db_session.commit()
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="ci-agent",
            idempotency_key=uuid.uuid4(),
        )
        waiting = False
        cleaned = False

        async def select(*args: Any, **kwargs: Any) -> Any:
            nonlocal waiting
            waiting = True
            raise test_agent.CiLimitWaitError(datetime.now(UTC))

        async def cancelled(_run_id: uuid.UUID) -> bool:
            return waiting

        async def cleanup(_run_id: uuid.UUID) -> None:
            nonlocal cleaned
            cleaned = True

        async def unexpected_session(**kwargs: Any) -> Any:
            raise AssertionError("Сессия не должна запускаться во время ожидания")

        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if set(values) != {"heartbeat_at"}:
                await test_runs.update_run(run_id, **values)

        monkeypatch.setattr(test_agent, "update_run", update)
        monkeypatch.setattr(test_agent, "ci_agent_route", select)
        monkeypatch.setattr(test_agent, "session_config_dir", lambda _: tmp_path)
        monkeypatch.setattr(test_agent, "cancelled", cancelled)
        monkeypatch.setattr(test_agent, "cleanup_run", cleanup)
        monkeypatch.setattr(test_agent, "build_session_cli_env", unexpected_session)
        await test_agent.execute_ci_agent(run.id)
        await db_session.refresh(run)
        assert run.status == "cancelled", run.error
        assert cleaned

    async def test_wait_releases_worker_and_cancellation_bypasses_deadline(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        authed_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        import asyncio
        from datetime import UTC, datetime, timedelta

        from tasks import test_runs as jobs

        task, repository = configured_task
        assert repository.test_profile is not None
        repository.test_profile["commands"]["lint"] = "echo lint"
        await db_session.commit()
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="ci-agent",
            idempotency_key=uuid.uuid4(),
        )
        probes = 0
        scheduled: list[dict[str, Any]] = []
        cleaned = []

        async def no_quota(*args: Any, **kwargs: Any) -> Any:
            nonlocal probes
            probes += 1
            raise test_agent.CiLimitWaitError(datetime.now(UTC) + timedelta(hours=5))

        async def cleanup(run_id: uuid.UUID) -> None:
            await db_session.refresh(run)
            assert run.status == "cancelled"
            cleaned.append(run_id)

        for module in (test_agent, test_runs, jobs):
            monkeypatch.setattr(
                module, "async_session_factory", _non_closing_session_factory(db_session)
            )
        monkeypatch.setattr(test_agent, "ci_agent_route", no_quota)
        monkeypatch.setattr(test_agent, "session_config_dir", lambda _: tmp_path)
        monkeypatch.setattr(test_agent, "cleanup_run", cleanup)
        monkeypatch.setattr(
            jobs.execute_test_run, "apply_async", lambda **kwargs: scheduled.append(kwargs)
        )
        monkeypatch.setattr(jobs.execute_test_run, "delay", lambda _: None)
        async with asyncio.timeout(1):
            await jobs._execute(run.id)
        await db_session.refresh(run)
        assert run.status == "awaiting_limit"
        assert run.next_attempt_at is not None and run.next_attempt_at > datetime.now(UTC)
        assert len(scheduled) == 1
        assert 0 < scheduled[0]["countdown"] <= 30
        assert not (tmp_path / "test-agents" / str(run.id)).exists()
        assert not cleaned
        await jobs._execute(run.id)  # Ранняя повторная доставка не запускает агента.
        assert probes == 1
        assert len(scheduled) == 1
        response = await authed_client.post(f"/tasks/{task.id}/test-runs/{run.id}/stop")
        assert response.status_code == 200
        await jobs._execute(run.id)
        await db_session.refresh(run)
        assert run.status == "cancelled"
        assert cleaned == [run.id]
        assert probes == 1

    async def test_recovery_redelivers_only_due_or_cancelled_waits(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from tasks.test_runs import execute_test_run

        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        run.source = "ci-agent"
        run.status = "awaiting_limit"
        run.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
        await db_session.commit()
        dispatched: list[str] = []

        async def docker(*args: str) -> str:
            return ""

        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "docker_command", docker)
        monkeypatch.setattr(execute_test_run, "delay", dispatched.append)
        await test_runs.recover_runs()
        assert not dispatched
        run.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
        await test_runs.recover_runs()
        assert dispatched == [str(run.id)]
        dispatched.clear()
        run.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
        run.cancel_requested = True
        await db_session.commit()
        await test_runs.recover_runs()
        assert dispatched == [str(run.id)]


class TestExecutionDiagnostics:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Эти сценарии проверяют итог/диагностику, допуск проверяется отдельно.
        monkeypatch.setattr(
            test_admission,
            "acquire",
            AsyncMock(
                return_value=(
                    {"slot": 0, "memory": 768 * 1024 * 1024, "stage": "run"},
                    None,
                )
            ),
        )

    @pytest.mark.parametrize(
        ("failure", "expected_status", "reason"),
        [
            (test_runs.RunCancelled(), "cancelled", "user_cancelled"),
            (TimeoutError(), "timed_out", "timeout"),
            (test_runs.ComposeFailed(143, "terminated"), "ci_error", "unknown_exit"),
            (test_runs.ComposeFailed(255, "ssh failed"), "ci_error", "unknown_exit"),
            (test_runs.ComposeFailed(-15, "terminated"), "ci_error", "signal"),
            (test_runs.ComposeFailed(1, "assertion"), "failed", None),
            (asyncio.CancelledError(), "ci_error", "executor_cancelled"),
        ],
    )
    async def test_result_records_actual_interruption(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        failure: BaseException,
        expected_status: str,
        reason: str | None,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        original_update = test_runs.update_run

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if "heartbeat_at" not in values:
                await original_update(run_id, **values)

        async def prepare(*args: Any, **kwargs: Any) -> None:
            pass

        async def command(*args: Any, **kwargs: Any) -> str:
            raise failure

        async def reports(*args: Any, **kwargs: Any) -> list[str]:
            return []

        async def cleanup(*args: Any, **kwargs: Any) -> None:
            pass

        async def docker(*args: Any, **kwargs: Any) -> str:
            return '{"OOMKilled": false}'

        monkeypatch.setattr(test_runs, "update_run", update)
        monkeypatch.setattr(test_runs, "prepare", prepare)
        monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)
        monkeypatch.setattr(test_runs, "save_reports", reports)
        monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
        monkeypatch.setattr(test_runs, "docker_command", docker)
        if isinstance(failure, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await test_runs.execute_run(run.id)
        else:
            await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert run.status == expected_status
        assert run.termination_reason == reason

    @pytest.mark.parametrize(
        ("state", "reason"),
        [
            ('{"OOMKilled": true}', "oom_killed"),
            ('{"OOMKilled": false}', "unknown_exit"),
            ("", "unknown_exit"),
        ],
    )
    async def test_oom_requires_docker_evidence(
        self,
        monkeypatch: pytest.MonkeyPatch,
        state: str,
        reason: str,
    ) -> None:
        async def docker(*args: Any) -> str:
            return state

        monkeypatch.setattr(test_runs, "docker_command", docker)
        assert await test_runs.container_exit_reason(uuid.uuid4()) == reason


class TestAgentFailureRace:
    @pytest.mark.parametrize("status", ["passed", "failed", "timed_out"])
    async def test_result_wins_race(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        original = db_session.execute
        raced = False

        async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal raced
            if not raced and "termination_reason=CASE" in str(statement):
                raced = True
                await original(
                    sa.update(TestRun)
                    .where(TestRun.id == run.id)
                    .values(status=status, error="actual result")
                )
            return await original(statement, *args, **kwargs)

        monkeypatch.setattr(db_session, "execute", execute)
        await test_agent.record_agent_failure(run.id, "model failed", "agent_error")
        await db_session.refresh(run)
        assert raced
        assert run.status == status
        assert run.error == "actual result"
        assert run.summary_error == "model failed"


class TestNewRunArtifacts:
    async def test_resets_cleanup_mark(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
    ) -> None:
        task, repository = configured_task
        task.artifacts_cleaned_at = task.created_at
        await db_session.commit()
        await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        await db_session.refresh(task)
        assert task.artifacts_cleaned_at is None


class TestDependencyResourceDiagnostics:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Эти сценарии проверяют итог/диагностику, допуск проверяется отдельно.
        monkeypatch.setattr(
            test_admission,
            "acquire",
            AsyncMock(
                return_value=(
                    {"slot": 0, "memory": 768 * 1024 * 1024, "stage": "run"},
                    None,
                )
            ),
        )

    async def test_preparation_oom(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:

        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        original_update = test_runs.update_run

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if "heartbeat_at" not in values:
                await original_update(run_id, **values)

        monkeypatch.setattr(test_runs, "update_run", update)
        cleaned = False

        async def prepare(*args: Any) -> None:
            raise test_runs.ComposeFailed(1, "dependency exited")

        async def finish(self: Any, *, failed: bool) -> RunResources:
            assert not cleaned and failed
            return RunResources(
                finalized=True,
                containers=[
                    ContainerResources(
                        id="mysql",
                        name="mysql",
                        service="master_db",
                        status="exited",
                        measured_at=datetime.now(UTC),
                        oom_killed=True,
                        exit_code=1,
                        logs="Unable to start server",
                    )
                ],
            )

        async def cleanup(*args: Any, **kwargs: Any) -> None:
            nonlocal cleaned
            await db_session.refresh(run)
            assert run.resource_usage is not None
            assert RunResources.model_validate(run.resource_usage).containers[0].oom_killed
            cleaned = True

        async def sample(self: Any) -> RunResources:
            return RunResources()

        async def reports(*args: Any, **kwargs: Any) -> list[str]:
            return []

        monkeypatch.setattr(test_runs, "prepare", prepare)
        monkeypatch.setattr(TestRunMonitor, "finish", finish)
        monkeypatch.setattr(TestRunMonitor, "sample", sample)
        monkeypatch.setattr(test_runs, "save_reports", reports)
        monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
        await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert cleaned
        assert run.status == "ci_error" and run.termination_reason == "oom_killed"
        assert run.error and "master_db" in run.error


class TestResourceApi:
    async def test_list_and_detail(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        authed_client: AsyncClient,
    ) -> None:

        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        run.resource_usage = RunResources(
            finalized=True,
            containers=[
                ContainerResources(
                    id="mysql",
                    name="mysql",
                    service="master_db",
                    status="exited",
                    measured_at=datetime.now(UTC),
                    oom_killed=True,
                    logs="Saved stderr",
                )
            ],
        ).model_dump(mode="json")
        await db_session.commit()
        listing = await authed_client.get(f"/tasks/{task.id}/test-runs")
        assert listing.status_code == 200
        row = listing.json()[0]["resource_usage"]["containers"][0]
        assert row["oom_killed"] and row["logs"] is None
        detail = await authed_client.get(f"/tasks/{task.id}/test-runs/{run.id}")
        assert detail.status_code == 200
        assert detail.json()["resource_usage"]["containers"][0]["logs"] == "Saved stderr"


class TestMetricFailureIsolation:
    @pytest.fixture(autouse=True)
    def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Эти сценарии проверяют итог/диагностику, допуск проверяется отдельно.
        monkeypatch.setattr(
            test_admission,
            "acquire",
            AsyncMock(
                return_value=(
                    {"slot": 0, "memory": 768 * 1024 * 1024, "stage": "run"},
                    None,
                )
            ),
        )

    @pytest.mark.parametrize("legacy_profile", [False, True])
    @pytest.mark.parametrize(
        ("coverage_failed", "command_failed"), [(False, True), (True, False), (True, True)]
    )
    async def test_result_and_cleanup(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        authed_client: AsyncClient,
        coverage_failed: bool,
        command_failed: bool,
        legacy_profile: bool,
    ) -> None:

        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        original_update = test_runs.update_run

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if "heartbeat_at" not in values:
                await original_update(run_id, **values)

        monkeypatch.setattr(test_runs, "update_run", update)
        if legacy_profile:
            run.profile = {**run.profile, "ci_agent_execution_requested": True}
            await db_session.commit()
        monkeypatch.setattr(test_runs, "prepare", AsyncMock())

        async def command(executor: test_runs.ComposeExecutor, *args: Any, **kwargs: Any) -> str:
            if coverage_failed:
                executor.pytest_failures.feed(
                    START_PREFIX
                    + "{}\n"
                    + SUMMARY_PREFIX
                    + json.dumps(
                        {
                            "passed": 24,
                            "failed": 0,
                            "errors": 0,
                            "coverage_failed": True,
                        }
                    )
                    + "\n"
                )
                if not command_failed:
                    return "tests passed; coverage below threshold"
            raise test_runs.ComposeFailed(1, "test failed")

        monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)
        monkeypatch.setattr(TestRunMonitor, "sample", AsyncMock(return_value=RunResources()))
        monkeypatch.setattr(
            TestRunMonitor, "finish", AsyncMock(side_effect=RuntimeError("diagnostic failed"))
        )
        monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
        cleanup = AsyncMock()
        monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
        await test_runs.execute_run(run.id)
        await db_session.refresh(run)
        assert run.status == ("failed" if command_failed else "passed")
        assert run.exit_code == (1 if command_failed else 0)
        assert run.execution_result is not None
        assert run.error == ("Проверки не прошли (код 1)" if command_failed else None)
        if coverage_failed:
            assert run.execution_result["pytest_summary"]["passed"] == 24
        else:
            assert run.execution_result["pytest_summary"] is None
        listing = await authed_client.get(f"/tasks/{task.id}/test-runs")
        assert listing.status_code == 200
        assert (
            listing.json()[0]["execution_result"]["pytest_summary"]
            == run.execution_result["pytest_summary"]
        )
        detail = await authed_client.get(f"/tasks/{task.id}/test-runs/{run.id}")
        assert detail.status_code == 200
        assert (
            detail.json()["execution_result"]["pytest_summary"]
            == run.execution_result["pytest_summary"]
        )
        assert run.finished_at is not None
        assert RunResources.model_validate(run.resource_usage).finalized
        cleanup.assert_awaited_once()

    @pytest.mark.parametrize(
        ("failure", "expected_status", "exit_code"),
        [
            (None, "passed", 0),
            (test_runs.ComposeFailed(1, "assertion"), "failed", 1),
            (test_runs.ComposeFailed(125, "executor error"), "ci_error", 125),
            (test_runs.RunCancelled(), "cancelled", None),
            (TimeoutError(), "timed_out", None),
        ],
    )
    @pytest.mark.parametrize("slow_stop", [False, True])
    async def test_lost_cancel_finalizes(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        failure: BaseException | None,
        expected_status: str,
        exit_code: int | None,
        slow_stop: bool,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
        monkeypatch.setattr("services.test_run_metrics.SAMPLING_STOP_TIMEOUT_SECONDS", 0.01)
        started = asyncio.Event()
        samples = 0

        async def sample(monitor: TestRunMonitor) -> RunResources:
            nonlocal samples
            samples += 1
            if samples == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # Внешний вызов потерял отмену или задержал остановку.
                    if slow_stop:
                        await asyncio.Event().wait()
            return monitor.snapshot.model_copy(deep=True)

        async def command(*args: Any, **kwargs: Any) -> str:
            await started.wait()
            if failure is not None:
                raise failure
            # Поздняя остановка не должна затирать подтверждённый результат.
            await test_runs.update_run(run.id, cancel_requested=True)
            return "tests completed"

        monkeypatch.setattr(test_runs, "prepare", AsyncMock())
        monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)
        monkeypatch.setattr(TestRunMonitor, "sample", sample)
        monkeypatch.setattr(TestRunMonitor, "_sample", AsyncMock())
        monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
        cleanup = AsyncMock()
        monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
        await asyncio.wait_for(test_runs.execute_run(run.id), 2)
        await db_session.refresh(run)
        assert (run.status, run.exit_code) == (expected_status, exit_code)
        assert run.finished_at is not None
        resources = RunResources.model_validate(run.resource_usage)
        assert resources.finalized
        assert bool(resources.collection_error) == slow_stop
        assert all(phase.finished_at is not None for phase in resources.phases)
        assert samples == 1
        cleanup.assert_awaited_once()

    @pytest.mark.parametrize("status", ["passed", "failed", "cancelled", "timed_out", "ci_error"])
    async def test_late_heartbeat_preserves_result(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
    ) -> None:
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        run.status = status
        run.resource_usage = RunResources(finalized=True).model_dump(mode="json")
        await db_session.commit()
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        await test_runs.update_run(
            run.id,
            only_active=True,
            heartbeat_at=datetime.now(UTC),
            resource_usage=RunResources(finalized=False).model_dump(mode="json"),
        )
        await db_session.refresh(run)
        assert run.status == status
        assert RunResources.model_validate(run.resource_usage).finalized

    async def test_invalid_utf8_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        process = SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(b"out\xff", b"err\xfe"))
        )
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
        output = await test_runs.docker_command("logs", "container")
        assert "out" in output and "err" in output and "\ufffd" in output


class TestMemoryHistoryIntegration:
    @pytest.mark.parametrize("complete", [True, False])
    async def test_real_history_is_loaded_and_used_for_admission(
        self,
        complete: bool,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from services import test_memory_history as history
        from services import test_service_pool as pool
        from services.test_resources import MIB

        task, repository = configured_task
        monkeypatch.setattr(
            history, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(history, "task_repos_path", lambda _: str(tmp_path))
        monkeypatch.setattr(pool, "resolve_repos_root", lambda: tmp_path)
        monkeypatch.setattr(test_admission, "usage", AsyncMock(return_value=(500 * MIB, {})))
        profile = repository.test_profile
        assert profile is not None
        previous = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        (tmp_path / repository.name).mkdir()
        keys = history.configuration_keys(previous.profile, tmp_path / repository.name, "unit")
        previous.status = "passed"
        previous.finished_at = datetime.now(UTC)
        previous.resource_usage = {
            "memory_history": {"keys": keys},
            "memory_observations": {
                "run": {"complete": complete, "samples": 5, "combined_peak_bytes": 400 * MIB}
            },
        }
        await db_session.commit()
        current = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        learned = await history.prepare(current)
        assert learned["estimates"]["run"] == {
            "memory": 460 * MIB,
            "source": "history",
            "samples": 1,
            "partial_samples": int(not complete),
        }
        ticket, _ = await test_admission.acquire(
            docker=AsyncMock(),
            run_id=current.id,
            profile={**current.profile, "memory_history": learned},
            build=False,
            limits=test_admission.Policy(),
        )
        assert ticket and ticket["memory"] == 460 * MIB


class TestAdmissionCleanup:
    @pytest.fixture
    async def admitted_run(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> TestRun:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        monkeypatch.setattr(
            test_runs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
        monkeypatch.setattr(test_admission, "usage", AsyncMock(return_value=(500 * 1024**2, {})))
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        ticket, _ = await test_admission.acquire(
            docker=AsyncMock(),
            run_id=run.id,
            profile=run.profile,
            build=False,
            limits=test_admission.Policy(),
        )
        assert ticket
        return run

    async def test_sql_cleanup_failure_keeps_slot_without_global_startup_barrier(
        self,
        admitted_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from services import test_service_pool as pool

        run = admitted_run
        run.status = "passed"
        await db_session.commit()
        monkeypatch.setattr(pool, "cleanup", AsyncMock(side_effect=RuntimeError("SQL недоступен")))
        with pytest.raises(RuntimeError, match="SQL недоступен"):
            await test_runs._cleanup_run(run.id, include_agent=True)
        await db_session.refresh(run)
        assert run.cleanup_status == "failed"
        held = pool.read_json(pool.root() / "tickets.json")[str(run.id)]
        assert held["stage"] == "cleanup" and held["memory"] > 0
        next_ticket, _ = await test_admission.acquire(
            docker=AsyncMock(),
            run_id=uuid.uuid4(),
            profile={},
            build=False,
            limits=test_admission.Policy(),
        )
        assert next_ticket and next_ticket["slot"] != held["slot"]

    async def test_report_failure_finishes_startup_before_cleanup_is_called(
        self,
        admitted_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from services import test_service_pool as pool

        run = admitted_run
        monkeypatch.setattr(test_runs, "prepare", AsyncMock())
        monkeypatch.setattr(test_runs.ComposeExecutor, "command", AsyncMock(return_value=""))
        monkeypatch.setattr(
            test_runs, "save_reports", AsyncMock(side_effect=OSError("диск недоступен"))
        )
        dispatch = Mock()
        monkeypatch.setattr(cleanup_test_run, "apply_async", dispatch)
        held = pool.read_json(pool.root() / "tickets.json")[str(run.id)]
        assert await test_runs._execute_owned_attempt(run.id, admission=held)
        dispatch.assert_called_once_with(args=[str(run.id)], countdown=5)
        await db_session.refresh(run)
        assert run.termination_reason == "report_error" and run.cleanup_status == "failed"
        saved = pool.read_json(pool.root() / "tickets.json")[str(run.id)]
        assert saved["stage"] == "cleanup" and saved["slot"] == held["slot"]


class TestAdmissionDeferralRace:
    @pytest.fixture
    async def waiting_run(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> TestRun:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        # Разные identity map: исполнитель держит устаревший снимок, родитель пишет отдельно.
        sessions = async_sessionmaker(
            bind=db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        monkeypatch.setattr(test_runs, "async_session_factory", sessions)
        monkeypatch.setattr(test_agent, "async_session_factory", sessions)
        monkeypatch.setattr("services.test_memory_history.prepare", AsyncMock(return_value={}))
        task, repository = configured_task
        run = await test_runs.create_run(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            source="manual",
            idempotency_key=uuid.uuid4(),
        )
        run.status = "agent"
        await db_session.commit()
        return run

    @pytest.mark.parametrize("terminal_status", ["ci_error", "cancelled", "failed", "passed"])
    async def test_parent_finishes_during_admission_without_redelivery(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        terminal_status: str,
    ) -> None:
        from tasks.test_runs import execute_test_run

        run = waiting_run

        async def reject_after_parent_finishes(*args: Any, **kwargs: Any) -> tuple[None, str]:
            if terminal_status in {"ci_error", "cancelled"}:
                if terminal_status == "cancelled":
                    await test_runs.update_run(run.id, cancel_requested=True)
                await test_agent.record_agent_failure(run.id, "SDK завершился", "agent_error")
            else:
                await test_runs.update_run(
                    run.id,
                    status=terminal_status,
                    finished_at=datetime.now(UTC),
                    termination_reason="parent_result",
                    resource_usage={"phase": "tests"},
                )
            return None, "Ожидание памяти"

        monkeypatch.setattr(
            test_admission, "acquire", AsyncMock(side_effect=reject_after_parent_finishes)
        )
        dispatch = AsyncMock()
        monkeypatch.setattr(execute_test_run, "apply_async", dispatch)
        assert await test_runs._execute_attempt(run.id) is False
        await db_session.refresh(run)
        assert run.status == terminal_status and run.finished_at is not None
        assert not (run.resource_usage or {}).get("wait_reason")
        assert run.termination_reason == (
            "user_cancelled"
            if terminal_status == "cancelled"
            else "agent_error"
            if terminal_status == "ci_error"
            else "parent_result"
        )
        dispatch.assert_not_called()

    @pytest.mark.parametrize("initial_status", ["agent", "queued", "retrying"])
    async def test_waiting_run_is_redelivered_only_after_committed_transition(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        initial_status: str,
    ) -> None:
        from unittest.mock import Mock

        from tasks.test_runs import execute_test_run

        run = waiting_run
        run.status = initial_status
        await db_session.commit()
        monkeypatch.setattr(
            test_admission, "acquire", AsyncMock(return_value=(None, "Ожидание памяти"))
        )
        dispatch = Mock()
        monkeypatch.setattr(execute_test_run, "apply_async", dispatch)
        assert await test_runs._execute_attempt(run.id) is None
        await db_session.refresh(run)
        assert run.status == ("queued" if initial_status == "agent" else initial_status)
        assert run.resource_usage and run.resource_usage["wait_reason"] == "Ожидание памяти"
        assert run.finished_at is None
        dispatch.assert_not_called()  # Повтор публикуется внешней Celery-задачей.

    @pytest.mark.parametrize("requested", [False, True])
    async def test_single_redelivery(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        requested: bool,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        run.source = "ci-agent"
        run.profile = {**run.profile, "ci_agent_execution_requested": requested}
        await db_session.commit()
        monkeypatch.setattr(jobs, "async_session_factory", _non_closing_session_factory(db_session))
        monkeypatch.setattr(test_admission, "queue_predecessor", AsyncMock(return_value=None))
        agent = AsyncMock(return_value=True)
        command = AsyncMock()
        monkeypatch.setattr(jobs, "execute_ci_agent", agent)
        monkeypatch.setattr(jobs, "execute_run", command)
        dispatch = Mock()
        monkeypatch.setattr(jobs.execute_test_run, "apply_async", dispatch)
        await jobs._execute(run.id)
        assert agent.await_count == (0 if requested else 1)
        assert command.await_count == (1 if requested else 0)
        dispatch.assert_called_once()

    @pytest.mark.parametrize("cleanup_status", ["failed", "running"])
    async def test_cleanup_guard(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        cleanup_status: str,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        run.cleanup_status = cleanup_status
        run.source = "ci-agent"
        run.profile = {**run.profile, "ci_agent_execution_requested": True}
        await db_session.commit()
        monkeypatch.setattr(jobs, "async_session_factory", _non_closing_session_factory(db_session))
        agent, command, dispatch = AsyncMock(), AsyncMock(), Mock()
        monkeypatch.setattr(jobs, "execute_ci_agent", agent)
        monkeypatch.setattr(jobs, "execute_run", command)
        monkeypatch.setattr(jobs.execute_test_run, "apply_async", dispatch)
        await jobs._execute(run.id)
        agent.assert_not_awaited()
        command.assert_not_awaited()
        dispatch.assert_not_called()

    @pytest.mark.parametrize("fails", [False, True])
    async def test_ticket_cleanup(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        fails: bool,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        run.source = "ci-agent"
        run.termination_reason = "resource_wait"
        await db_session.commit()
        pool.write_json(
            pool.root() / "tickets.json",
            {
                str(run.id): {"slot": 0, "memory": 512 * 1024 * 1024, "kind": "agent"},
            },
        )
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
        monkeypatch.setattr(
            pool,
            "cleanup",
            AsyncMock(
                side_effect=RuntimeError("очистка не подтверждена") if fails else None,
            ),
        )
        if fails:
            with pytest.raises(RuntimeError, match="очистка не подтверждена"):
                await test_runs.cleanup_run(run.id, reschedule_retries=False)
        else:
            await test_runs.cleanup_run(run.id, reschedule_retries=False)
        await db_session.refresh(run)
        assert run.status == "queued"
        assert run.cleanup_status == ("failed" if fails else "done")
        assert (str(run.id) in pool.read_json(pool.root() / "tickets.json")) == fails

    async def test_resume_finalization(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        run = waiting_run
        run.status = "ci_error"
        run.cleanup_status = "failed"
        run.execution_result = {"phase": "reports"}
        await db_session.commit()
        monkeypatch.setattr(jobs, "async_session_factory", _non_closing_session_factory(db_session))
        command = AsyncMock()
        monkeypatch.setattr(jobs, "execute_run", command)
        await jobs._execute(run.id)
        command.assert_awaited_once_with(run.id)

    @pytest.mark.parametrize("cleanup_status", ["pending", "running", "failed"])
    @pytest.mark.parametrize("cancelled", [False, True])
    async def test_cleanup_recovery(
        self,
        *,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        cleanup_status: str,
        cancelled: bool,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        run.termination_reason = "resource_wait"
        run.cancel_requested = cancelled
        run.cleanup_status = cleanup_status
        await db_session.commit()
        monkeypatch.setattr(
            jobs, "async_session_factory", getattr(test_runs, "async_session_factory")
        )
        command, agent = AsyncMock(), AsyncMock()
        cleanup_dispatch, execute_dispatch = Mock(), Mock()
        monkeypatch.setattr(jobs, "execute_run", command)
        monkeypatch.setattr(jobs, "execute_ci_agent", agent)
        monkeypatch.setattr(jobs.cleanup_test_run, "apply_async", cleanup_dispatch)
        monkeypatch.setattr(jobs.execute_test_run, "delay", execute_dispatch)
        await jobs._execute(run.id)
        cleanup_dispatch.assert_called_once_with(args=[str(run.id)], countdown=5)
        command.assert_not_awaited()
        agent.assert_not_awaited()

        async def cleanup(identity: uuid.UUID) -> None:
            assert identity == run.id
            await test_runs.update_run(identity, cleanup_status="done")

        monkeypatch.setattr(jobs, "cleanup_run", cleanup)
        await jobs._cleanup_and_resume(run.id)
        execute_dispatch.assert_called_once_with(str(run.id))

    async def test_busy_cleanup(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        run.cleanup_status = "pending"
        await db_session.commit()
        monkeypatch.setattr(
            jobs, "async_session_factory", getattr(test_runs, "async_session_factory")
        )

        await redis_client.set(lock_key(run.id, "test-cleanup"), "previous-owner", ex=60)
        dispatch = Mock()
        monkeypatch.setattr(jobs.execute_test_run, "delay", dispatch)
        with pytest.raises(RuntimeError, match="не подтверждена"):
            await jobs._cleanup_and_resume(run.id)
        dispatch.assert_not_called()

    @pytest.mark.parametrize("status", ["queued", "preparing", "passed"])
    async def test_priority_update(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
    ) -> None:
        run = waiting_run
        run.status = status
        run.resource_usage = {"finalized": True, "diagnosis": {"category": "passed"}}
        await db_session.commit()
        changed = await test_runs.defer_for_predecessor(run.id, "Ожидание более раннего прогона")
        await db_session.refresh(run)
        assert changed == (status == "queued")
        assert run.resource_usage["finalized"]
        assert run.resource_usage["diagnosis"]["category"] == "passed"
        assert ("wait_reason" in run.resource_usage) == (status == "queued")

    async def test_priority_race(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        await db_session.commit()
        monkeypatch.setattr(
            jobs, "async_session_factory", getattr(test_runs, "async_session_factory")
        )

        async def predecessor(*args: Any) -> str:
            await test_runs.update_run(run.id, status="passed", resource_usage={"finalized": True})
            return "Ожидание более раннего прогона"

        monkeypatch.setattr(test_admission, "queue_predecessor", predecessor)
        dispatch = Mock()
        monkeypatch.setattr(jobs.execute_test_run, "apply_async", dispatch)
        await jobs._execute(run.id)
        await db_session.refresh(run)
        assert run.status == "passed" and run.resource_usage == {"finalized": True}
        dispatch.assert_not_called()

    async def test_periodic_cleanup(
        self,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        run = waiting_run
        run.status = "queued"
        run.termination_reason = "resource_wait"
        run.cleanup_status = "failed"
        await db_session.commit()
        monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
        cleanup_dispatch, execute_dispatch = Mock(), Mock()
        monkeypatch.setattr(jobs.cleanup_test_run, "delay", cleanup_dispatch)
        monkeypatch.setattr(jobs.execute_test_run, "delay", execute_dispatch)
        await test_runs.recover_runs()
        cleanup_dispatch.assert_called_once_with(str(run.id))
        execute_dispatch.assert_not_called()

    @pytest.mark.parametrize(
        "impossible,cancelled", [(False, False), (True, False), (False, True), ("shared", False)]
    )
    async def test_waiter_priority(
        self,
        *,
        waiting_run: TestRun,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        impossible: bool | str,
        cancelled: bool,
    ) -> None:

        old = waiting_run
        old.status = "queued"
        old.resource_usage = {"wait_reason": "Ожидание памяти"}
        old.cancel_requested = cancelled
        old.profile = {
            "memory_reservation_mb": 2400
            if impossible == "shared"
            else 5000
            if impossible
            else 512,
            "shared_services": False,
        }
        old.created_at = datetime.now(UTC) - timedelta(minutes=5)
        new = TestRun(
            task_id=old.task_id,
            repository_id=old.repository_id,
            repository_name=old.repository_name,
            source="manual",
            check="unit",
            idempotency_key=uuid.uuid4(),
            profile={},
            status="queued",
            logs="",
        )
        db_session.add(new)
        await db_session.commit()
        monkeypatch.setattr(
            test_admission, "async_session_factory", _non_closing_session_factory(db_session)
        )
        monkeypatch.setattr(
            test_admission, "policy", AsyncMock(return_value=test_admission.Policy())
        )
        monkeypatch.setattr(
            test_admission,
            "usage",
            AsyncMock(return_value=((950 if impossible == "shared" else 500) * 1024 * 1024, {})),
        )
        monkeypatch.setattr(
            test_admission, "build_admission_disk_reason", lambda *a, **k: (None, {})
        )
        reason = await test_admission.queue_predecessor(new, AsyncMock())
        assert bool(reason) == (not impossible and not cancelled)
        if reason:
            assert str(old.id) in reason


@pytest.mark.parametrize("stage", ["preparation", "tests", "passed"])
async def test_preparation_and_command_have_separate_cancellable_timeouts(
    stage: str,
    configured_task: tuple[Task, Repository],
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task, repository = configured_task
    run = await test_runs.create_run(
        db=db_session,
        task=task,
        repository_id=repository.id,
        check="unit",
        source="manual",
        idempotency_key=uuid.uuid4(),
    )
    run.profile = {**run.profile, "timeout_seconds": 20, "preparation_timeout_seconds": 10}
    await db_session.commit()
    monkeypatch.setattr(
        test_runs, "async_session_factory", _non_closing_session_factory(db_session)
    )
    monkeypatch.setattr(test_runs, "run_directory", lambda *_: tmp_path)
    budgets: list[float | None] = []
    actual_timeout = asyncio.timeout

    def timeout(seconds: float | None) -> asyncio.Timeout:
        if seconds in (10, 20):
            budgets.append(seconds)
            return actual_timeout(0.02)
        return actual_timeout(seconds)

    monkeypatch.setattr(asyncio, "timeout", timeout)

    async def prepare(executor: Any) -> None:
        if stage == "preparation":
            await asyncio.sleep(0.1)

    async def command(*args: Any, **kwargs: Any) -> str:
        if stage == "tests":
            await asyncio.sleep(0.1)
        return ""

    cleanup = AsyncMock()
    monkeypatch.setattr(test_runs, "prepare", prepare)
    monkeypatch.setattr(test_runs.ComposeExecutor, "command", command)
    monkeypatch.setattr(test_runs, "cleanup_run", cleanup)
    monkeypatch.setattr(test_runs, "save_reports", AsyncMock(return_value=[]))
    monkeypatch.setattr(test_runs, "docker_command", AsyncMock(return_value=""))
    await test_runs._execute_owned_attempt(run.id)
    await db_session.refresh(run)
    assert budgets == ([10] if stage == "preparation" else [10, 20])
    assert run.status == ("passed" if stage == "passed" else "timed_out")
    if stage != "passed":
        assert ("Подготовка" if stage == "preparation" else "Команда") in (run.error or "")
    cleanup.assert_awaited_once()
