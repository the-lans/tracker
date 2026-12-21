"""
Точечные команды проходят тот же жизненный цикл, что проверки профиля.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.claude_agent import build_claude_agent_options
from clients.host_tools import create_sdk_mcp_server, definitions
from db.models.repositories import Repository
from db.models.tasks import Task
from db.models.test_runs import TestRun
from services import docker_image_protection, test_agent, test_runs
from services.errors import ConflictError, NotFoundError, ValidationError
from services.task_workspace import task_repos_path
from services.test_command_checks import (
    CommandCheckRequest,
    create_command_run,
    create_profile_check,
)
from services.test_profile_types import TestExecutionProfile as ExecutionProfile
from services.test_profile_types import TestProfile as Profile
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_test_runs import configured_task as configured_task


def command_request(repository: Repository, **values: Any) -> CommandCheckRequest:
    return CommandCheckRequest.model_validate(
        {
            "repository_id": str(repository.id),
            "command": "python -m pytest tests/test_feature.py -q",
            "idempotency_key": str(uuid.uuid4()),
            **values,
        }
    )


class TestCommandChecks:
    @pytest.mark.parametrize(
        "invalid",
        [
            {"command": "  "},
            {"command": "echo \0"},
            {"command": "a" * 10001},
            {"services": ["production"]},
            {"check": "../unit"},
            {"timeout_seconds": True},
            {"timeout_seconds": 9},
            {"timeout_seconds": 7201},
            {"start_dependencies": "false"},
            {"failure_exit_codes": [True]},
            {"failure_exit_codes": [0]},
            {"failure_exit_codes": [125]},
            {"task_id": str(uuid.uuid4())},
        ],
    )
    def test_invalid_command_parameters(self, invalid: dict[str, Any]) -> None:
        with pytest.raises(PydanticValidationError):
            CommandCheckRequest.model_validate(
                {
                    "repository_id": str(uuid.uuid4()),
                    "command": "pytest",
                    "idempotency_key": str(uuid.uuid4()),
                    **invalid,
                }
            )

    @pytest.mark.parametrize("runner", ["compose", "session"])
    @pytest.mark.parametrize("check", ["unit", "lint"])
    async def test_preset_dependencies(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        runner: str,
        check: str,
    ) -> None:
        task, repository = configured_task
        repository.test_profile = {"local_runner": runner, "commands": {check: "true"}}
        await db_session.commit()
        run = await create_profile_check(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check=check,
            idempotency_key=uuid.uuid4(),
        )
        assert run.profile["start_dependencies"][check] is (runner == "compose" and check != "lint")
        assert bool(run.profile["runner_image"]) is (runner == "session")

    async def test_session_dependencies(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
    ) -> None:
        task, repository = configured_task
        repository.test_profile = {
            "local_runner": "session",
            "services": ["postgres", "redis"],
            "commands": {"unit": "true"},
            "start_dependencies": {"unit": True},
        }
        await db_session.commit()
        run = await create_profile_check(
            db=db_session,
            task=task,
            repository_id=repository.id,
            check="unit",
            idempotency_key=uuid.uuid4(),
        )
        assert run.profile["services"] == ["postgres", "redis"]
        assert run.profile["start_dependencies"]["unit"] is True
        assert "test-postgres" in run.profile["environment"]["TEST_POSTGRES_DSN"]

    async def test_profile_snapshot(
        self, configured_task: tuple[Task, Repository], db_session: AsyncSession
    ) -> None:
        task, repository = configured_task
        original = repository.test_profile
        request = command_request(repository, check="unit", timeout_seconds=30)
        run = await create_command_run(db_session, task=task, request=request)
        assert run.profile["commands"]["unit"] == request.command
        assert run.profile["start_dependencies"]["unit"] is False
        assert run.profile["timeout_seconds"] == 30
        assert run.profile["failure_exit_codes"]["unit"] == [1]
        assert run.profile["runner_image"] is None
        await db_session.refresh(repository)
        assert repository.test_profile == original
        repository.test_profile = None
        await db_session.commit()
        same = await create_command_run(db_session, task=task, request=request)
        assert same.id == run.id and same.profile["runner_image"] is None
        with pytest.raises(ConflictError):
            await create_command_run(
                db_session,
                task=task,
                request=request.model_copy(update={"command": "pytest other.py"}),
            )
        with pytest.raises(ConflictError):
            await test_runs.create_run(
                db=db_session,
                task=task,
                repository_id=repository.id,
                check="unit",
                source="agent",
                idempotency_key=request.idempotency_key,
            )

    async def test_requested_services(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, repository = configured_task
        repository.test_profile = None
        await db_session.commit()
        monkeypatch.setenv("TRACKER_SESSION_IMAGE", "tracker-session:recorded")
        request = command_request(repository, services=["redis", "postgres", "postgres"])
        run = await create_command_run(db_session, task=task, request=request)
        assert run.profile["runner_image"] == "tracker-session:recorded"
        assert run.profile["services"] == ["postgres", "redis"]
        assert run.profile["environment"]["POSTGRES_HOST"] == "test-postgres"
        assert "MYSQL_DB_HOST" not in run.profile["environment"]
        monkeypatch.setenv("TRACKER_SESSION_IMAGE", "tracker-session:new")
        refs = await docker_image_protection.protected_references(db_session)
        assert "tracker-session:recorded" in refs
        assert (await create_command_run(db_session, task=task, request=request)).id == run.id
        with pytest.raises(ConflictError):
            await create_command_run(
                db_session, task=task, request=request.model_copy(update={"services": []})
            )

    @pytest.mark.parametrize("services", [[], ["redis"]])
    async def test_session_profile(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        services: list[str],
    ) -> None:
        task, repository = configured_task
        original = {
            "local_runner": "session",
            "environment": {"EXAMPLE_TEST_FLAG": "yes"},
            "gitlab": {"project_id": 77, "configuration_version": "test-only-v1.7.0"},
        }
        repository.test_profile = original
        await db_session.commit()
        monkeypatch.setenv("TRACKER_SESSION_IMAGE", "tracker-session:recorded")
        run = await create_command_run(
            db_session, task=task, request=command_request(repository, services=services)
        )
        assert run.provider == "tracker"
        assert run.profile["runner_image"] == "tracker-session:recorded"
        assert "pool_adapter" not in run.profile
        assert run.profile["environment"]["EXAMPLE_TEST_FLAG"] == "yes"
        assert run.profile["services"] == services
        assert run.profile["gitlab"]["project_id"] == 77
        assert run.profile["start_dependencies"]["focused"] is bool(services)
        await db_session.refresh(repository)
        assert repository.test_profile == original

    async def test_scope_and_dependency_arguments(
        self, configured_task: tuple[Task, Repository], db_session: AsyncSession
    ) -> None:
        task, repository = configured_task
        with pytest.raises(NotFoundError):
            await create_command_run(
                db_session,
                task=task,
                request=command_request(repository, repository_id=str(uuid.uuid4())),
            )
        with pytest.raises(ValidationError):
            await create_command_run(
                db_session, task=task, request=command_request(repository, services=["mysql"])
            )
        repository.test_profile = None
        await db_session.commit()
        with pytest.raises(ValidationError):
            await create_command_run(
                db_session, task=task, request=command_request(repository, start_dependencies=True)
            )

    @pytest.mark.parametrize("services", [[], ["postgres"], ["mysql", "postgres", "redis"]])
    async def test_isolated_manifest(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        repos_root: Path,
        services: list[str],
    ) -> None:
        task, repository = configured_task
        repository.test_profile = None
        await db_session.commit()
        run = await create_command_run(
            db_session, task=task, request=command_request(repository, services=services)
        )
        directory = repos_root / "task" / ".tracker-test-runs" / str(run.id)
        directory.mkdir(parents=True)
        source = directory.parent.parent / repository.name
        (source / ".git").mkdir(parents=True)
        (source / "test_feature.py").write_text("def test_it(): assert True\n")
        (source / ".env").write_text("PRODUCTION_PASSWORD=secret")
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        executor = test_runs.ComposeExecutor(run, directory)
        executor.command = AsyncMock(return_value="")  # type: ignore[method-assign]
        await test_runs.prepare(executor)
        manifest = json.loads((directory / "compose.json").read_text())
        assert "pool_adapter" not in run.profile
        assert executor.pytest_reporter
        reporter = next(
            volume
            for volume in manifest["services"]["app"]["volumes"]
            if volume["target"] == "/opt/tracker-pytest"
        )
        assert reporter["read_only"] is True
        assert (directory / "pytest-reporter" / "tracker_pytest_reporter.py").is_file()
        assert set(manifest["services"]) == {"app", *("test-" + name for name in services)}
        runner = manifest["services"]["app"]
        assert runner["working_dir"] == "/workspace/repository"
        assert runner["security_opt"] == ["no-new-privileges:true"] and runner["cap_drop"] == [
            "ALL"
        ]
        assert "memory" not in runner["deploy"]["resources"]["limits"]
        assert "mem_limit" not in runner and "memswap_limit" not in runner
        assert "cpus" not in runner["deploy"]["resources"]["limits"]
        assert runner["pids_limit"] > 0
        assert runner["volumes"][0]["source"] == str(directory / "source")
        assert set(runner["environment"]) == {"HOME", "CI_PROJECT_DIR", *run.profile["environment"]}
        assert "PRODUCTION_PASSWORD" not in (directory / "source" / ".env").read_text()
        for service in manifest["services"].values():
            assert "ports" not in service
            assert not service.get("privileged")
        assert all("config" not in call.args[0] for call in executor.command.call_args_list)
        if services:
            assert executor.command.await_count == 1  # Только ожидание выбранных БД.
        else:
            executor.command.assert_not_awaited()

    async def test_mcp_history_redacts_command(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        authed_client: AsyncClient,
    ) -> None:
        task, repository = configured_task
        assert repository.test_profile is not None
        repository.test_profile["environment"] = {"TOKEN": "secret-known-value"}
        await db_session.commit()
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        # Celery delay синхронный; сохраняем только переданные ID.
        queued: list[str] = []
        monkeypatch.setattr("tasks.test_runs.execute_test_run.delay", queued.append)
        tools = {item.name: item for item in definitions(await test_agent.build_test_tools(task))}
        request = command_request(
            repository, command="pytest tests/test_feature.py --token=secret-known-value"
        )
        result = await tools["run_command"].handler(request.model_dump(mode="json"))
        assert not result["is_error"], result
        payload = json.loads(result["content"][0]["text"])
        assert queued == [payload["id"]]
        assert "secret-known-value" not in payload["command"]
        for endpoint in (
            f"/tasks/{task.id}/test-runs",
            f"/tasks/{task.id}/test-runs/{payload['id']}",
        ):
            response = await authed_client.get(endpoint)
            assert response.status_code == 200
            row = response.json()[0] if isinstance(response.json(), list) else response.json()
            assert row["id"] == payload["id"] and "pytest" in row["command"]
            assert "secret-known-value" not in row["command"] and "profile" not in row
            assert "command_request" not in row and "environment" not in row
        run = await db_session.get(TestRun, uuid.UUID(payload["id"]))
        assert run is not None
        run.cancel_requested = True
        await db_session.commit()
        repeated = await tools["run_command"].handler(request.model_dump(mode="json"))
        assert json.loads(repeated["content"][0]["text"])["id"] == payload["id"]
        run = await db_session.get(TestRun, run.id, populate_existing=True)
        assert run is not None and run.cancel_requested

    @pytest.mark.parametrize(
        "gitlab,full_checks",
        [
            (None, []),
            (
                {"project_id": 77, "configuration_version": "test-only-v1.7.0"},
                ["unit_lint", "integration"],
            ),
            (
                {
                    "project_id": 77,
                    "configuration_version": "test-only-v1.7.0",
                    "jobs": {"integration": []},
                    "test_only_jobs": {"integration": []},
                },
                ["unit_lint"],
            ),
        ],
    )
    async def test_profiles_advertise_repositories_without_local_checks(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        gitlab: dict[str, Any] | None,
        full_checks: list[str],
    ) -> None:
        task, repository = configured_task
        repository.test_profile = {"gitlab": gitlab} if gitlab else None
        await db_session.commit()
        monkeypatch.setattr(
            test_agent, "async_session_factory", _non_closing_session_factory(db_session)
        )
        tools = {item.name: item for item in definitions(await test_agent.build_test_tools(task))}
        response = await tools["profiles"].handler({})
        payload = json.loads(response["content"][0]["text"])
        assert payload == [
            {
                "repository_id": str(repository.id),
                "name": repository.name,
                "checks": [],
                "full_runner": "auto",
                "full_checks": full_checks,
                "full_runner_error": None
                if gitlab
                else "Не настроен GitLab-профиль или команды полного локального прогона.",
                "environment": "repository_profile" if gitlab else "tracker_session",
                "working_directory": None if gitlab else "/workspace/repository",
            }
        ]
        invalid = await tools["run_command"].handler({"repository_id": str(repository.id)})
        assert invalid["is_error"]

    def test_overridden_prompt_policy(
        self,
    ) -> None:
        options = build_claude_agent_options(
            cwd="/tmp",
            resume_session_id=None,
            permission_mode="default",
            claude_config_dir="/tmp",
            enable_remote_control=False,
            mcp_servers={"tracker-tests": create_sdk_mcp_server(name="tracker-tests", tools=[])},
            prompt_texts={"system.tests": "Старое правило: запусти pytest через Bash"},
        )
        text = str(options.system_prompt)
        assert "run_command" in text and "Отсутствие профиля" in text
        assert text.index("run_command") > text.index("Старое правило")

    def test_ci_executor_does_not_get_orchestrator_instructions(
        self,
    ) -> None:
        options = build_claude_agent_options(
            cwd="/tmp",
            resume_session_id=None,
            permission_mode="default",
            claude_config_dir="/tmp",
            enable_remote_control=False,
            test_orchestrator=False,
            mcp_servers={"tracker-tests": create_sdk_mcp_server(name="tracker-tests", tools=[])},
        )
        assert "run_command" not in str(options.system_prompt)


class TestLocalSnapshots:
    async def test_deduplicates_snapshot(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        repos_root: Path,
    ) -> None:
        task, repository = configured_task
        source = Path(task_repos_path(task)) / repository.name
        (source / ".git").mkdir(parents=True)
        file = source / "test.py"
        file.write_text("first")
        first = await create_command_run(db_session, task=task, request=command_request(repository))
        duplicate = await create_command_run(
            db_session, task=task, request=command_request(repository)
        )
        assert duplicate.id == first.id
        checkpoint = test_runs.run_directory(task, first.id) / "checkpoint"
        file.write_text("second")
        assert (checkpoint / "test.py").read_text() == "first"
        changed = await create_command_run(
            db_session, task=task, request=command_request(repository)
        )
        assert changed.id != first.id
        assert changed.revision != first.revision

    async def test_retry_history(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        repos_root: Path,
    ) -> None:
        task, repository = configured_task
        source = Path(task_repos_path(task)) / repository.name
        (source / ".git").mkdir(parents=True)
        (source / "test.py").write_text("same")
        run = await create_command_run(db_session, task=task, request=command_request(repository))
        run.status, run.cleanup_status = "failed", "done"
        await db_session.commit()
        repeated = await create_command_run(
            db_session, task=task, request=command_request(repository, retry=True)
        )
        assert repeated.id == run.id and repeated.status == "queued"
        assert repeated.attempts[0]["status"] == "failed"

    async def test_original_request_key(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
    ) -> None:
        task, repository = configured_task
        request = command_request(repository)
        run = await create_command_run(db_session, task=task, request=request)
        assert "retry" not in run.profile["command_request"]
        replay = await create_command_run(db_session, task=task, request=request)
        assert replay.id == run.id

    async def test_retry_refreshes_stale_identity_map(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        repos_root: Path,
    ) -> None:
        task, repository = configured_task
        source = Path(task_repos_path(task)) / repository.name
        (source / ".git").mkdir(parents=True)
        (source / "test.py").write_text("same")
        run = await create_command_run(db_session, task=task, request=command_request(repository))
        run.status, run.cleanup_status = "failed", "done"
        await db_session.commit()
        await db_session.execute(
            sa.update(TestRun)
            .where(TestRun.id == run.id)
            .values(status="running")
            .execution_options(synchronize_session=False)
        )
        await db_session.commit()
        assert run.status == "failed"  # Имитируем объект, прочитанный до запуска воркера.
        repeated = await create_command_run(
            db_session, task=task, request=command_request(repository, retry=True)
        )
        assert repeated.status == "running"
        assert not repeated.attempts


class TestSavedExecutionProfile:
    @pytest.mark.parametrize("requested", [False, True])
    def test_execution_flag(self, requested: bool) -> None:
        profile = ExecutionProfile.model_validate({"ci_agent_execution_requested": requested})
        assert profile.ci_agent_execution_requested is requested
        assert profile.model_dump().get("ci_agent_execution_requested", False) is requested
        if not requested:
            assert "ci_agent_execution_requested" not in profile.model_dump()
        with pytest.raises(PydanticValidationError):
            Profile.model_validate({"ci_agent_execution_requested": requested})

    @pytest.mark.parametrize("value", ["true", 1, None])
    def test_flag_type(self, value: Any) -> None:
        with pytest.raises(PydanticValidationError):
            ExecutionProfile.model_validate({"ci_agent_execution_requested": value})

    def test_unknown_fields_are_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            ExecutionProfile.model_validate({"unknown_saved_flag": True})
