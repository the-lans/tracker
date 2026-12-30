"""
Общие данные и фикстура GitLab для проверок контракта и жизненного цикла.
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import create_sdk_mcp_server
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import RepositoryRole
from db.models.repositories import Repository
from db.models.tasks import TaskRepository
from db.models.test_runs import TestRun
from db.models.users import User
from services import gitlab_test_runs, test_agent
from services.errors import ExternalServiceError
from services.gitlab_test_contract import GitlabTestConfig
from services.test_profile_types import TestProfile
from tests.factories import make_task
from tests.test_plan_mode import _non_closing_session_factory
from tests.test_test_profile_detection import TEMPLATE_PROJECT, write_contract

SHA = "a" * 40


def pipeline(**values: Any) -> dict[str, Any]:
    return {
        "id": 42,
        "sha": SHA,
        "ref": "feature/test",
        "source": "api",
        "status": "success",
        "web_url": "https://gitlab.example/project/-/pipelines/42",
        **values,
    }


def job(name: str = "test:unit", **values: Any) -> dict[str, Any]:
    return {
        "id": 1 if name == "test:unit" else 2,
        "name": name,
        "status": "success",
        "failure_reason": None,
        **values,
    }


@pytest.fixture
async def gitlab_environment(
    db_session: AsyncSession,
    current_user: User,
    monkeypatch: pytest.MonkeyPatch,
    repos_root: Path,
    tmp_path: Path,
) -> SimpleNamespace:
    monkeypatch.setenv("TRACKER_GITLAB_TEMPLATE_PROJECT", TEMPLATE_PROJECT)
    config = GitlabTestConfig(project_id=33, configuration_version="test-only-v1.7.0")
    repository = Repository(
        name="shop-service",
        git_url="https://gitlab.example/group/shop.git",
        test_profile=TestProfile(gitlab=config).model_dump(),
    )
    db_session.add(repository)
    await db_session.flush()
    task = await make_task(db_session, created_by=current_user.id)
    db_session.add(
        TaskRepository(
            task_id=task.id,
            repository_id=repository.id,
            role=RepositoryRole.READ_WRITE,
            branch_name="feature/test",
            base_branch="master",
        )
    )
    await db_session.commit()
    contract_root = tmp_path / "remote-contract"
    write_contract(contract_root)

    async def repository_file(_project: int, filename: str, _revision: str) -> bytes | None:
        path = contract_root / filename
        return path.read_bytes() if path.is_file() else None

    client = SimpleNamespace(
        repository_file=AsyncMock(side_effect=repository_file),
        get_project=AsyncMock(return_value={"id": 33}),
        branch=AsyncMock(return_value={"protected": False, "commit": {"id": SHA}}),
        test_pipelines=AsyncMock(return_value=[pipeline()]),
        merge_request_test_pipelines=AsyncMock(return_value=[]),
        test_pipeline=AsyncMock(return_value=pipeline()),
        test_jobs=AsyncMock(return_value=[job(), job("lint")]),
        start_test_pipeline=AsyncMock(return_value=pipeline()),
        test_pipeline_variables=AsyncMock(
            return_value={
                "TEST_ONLY": "1",
                "TEST_PROFILE": "unit_lint",
                "TEST_CONFIGURATION_VERSION": "test-only-v1.7.0",
            }
        ),
        cancel_test_pipeline=AsyncMock(),
        test_contract=AsyncMock(
            return_value={"version": 1, "configuration_version": "test-only-v1.7.0"}
        ),
        coverage_only_result=AsyncMock(side_effect=ExternalServiceError("404", is_transient=False)),
        test_report_summary=AsyncMock(return_value={"test_suites": []}),
        test_report=AsyncMock(return_value={"test_suites": []}),
        _get=AsyncMock(return_value=[]),
    )

    async def trace(project_id: int, job_id: int) -> AsyncIterator[bytes]:
        raw = await client.test_trace(project_id, job_id)
        for start in range(0, len(raw), 65536):
            yield raw[start : start + 65536]

    client.iter_test_trace = trace
    client.test_trace = AsyncMock(return_value=b"test output")
    client.log_environment = lambda environment: environment

    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncSession]:
        yield db_session

    @asynccontextmanager
    async def open_client(
        _repository: Repository, _remote: Any = None
    ) -> AsyncIterator[SimpleNamespace]:
        yield client

    async def git(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        return 0, SHA if args[0] == "rev-parse" else "", ""

    monkeypatch.setattr(gitlab_test_runs, "test_client", open_client)
    monkeypatch.setattr("services.gitlab_test_logs.test_client", open_client)
    monkeypatch.setattr(gitlab_test_runs, "dispatch_test", lambda _: None)
    monkeypatch.setattr(gitlab_test_runs, "async_session_factory", factory)
    monkeypatch.setattr(gitlab_test_runs, "_run_git", git)
    monkeypatch.setattr("services.gitlab_test_runs.repository_path", lambda *_: repos_root)
    return SimpleNamespace(
        task=task, repository=repository, client=client, db=db_session, config=config
    )


@pytest.fixture
async def gitlab_tools(gitlab_environment: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:

    tools: dict[str, Any] = {}

    def capture(**kwargs: Any) -> Any:
        tools.update({item.name: item for item in kwargs["tools"]})
        return create_sdk_mcp_server(**kwargs)

    monkeypatch.setattr(test_agent, "create_sdk_mcp_server", capture)
    monkeypatch.setattr(
        test_agent, "async_session_factory", _non_closing_session_factory(gitlab_environment.db)
    )
    await test_agent.build_test_tools(gitlab_environment.task)
    return tools


def remote_state(run: TestRun) -> dict[str, Any]:
    assert run.remote is not None
    return run.remote


async def create_remote_run(environment: SimpleNamespace, **values: Any) -> TestRun:
    return await gitlab_test_runs.create_gitlab_run(
        db=environment.db,
        task=environment.task,
        repository_id=environment.repository.id,
        check="unit_lint",
        source="agent",
        idempotency_key=uuid.uuid4(),
        **values,
    )
