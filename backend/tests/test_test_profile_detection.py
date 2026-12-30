"""
Профиль без Compose: явный test-only контракт, доступы и отсутствие автосохранения.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
import yaml
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from clients.gitlab import GitlabClient
from db.models.repositories import Repository
from services import test_profile
from services.errors import ValidationError
from services.git_credentials import GitlabApiAccess
from services.gitlab_test_detection import MAX_CI_FILE_BYTES, detect_test_only_contract
from services.test_profile_types import TestProfile as Profile

NORMAL = (
    '($TEST_ONLY == null || $TEST_ONLY == "" || $TEST_ONLY == "0") '
    '&& ($TEST_PROFILE == null || $TEST_PROFILE == "")'
)
TEMPLATE_PROJECT = "example/infrastructure/ci-templates"


@pytest.fixture(autouse=True)
def configured_template_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACKER_GITLAB_TEMPLATE_PROJECT", TEMPLATE_PROJECT)


def write_contract(root: Path) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    for name in ("unittests.sh", "lint.sh", "integrationtests.sh"):
        (root / "scripts" / name).write_text("exit 0\n")
    (root / ".gitlab-ci.yml").write_text(
        yaml.safe_dump(
            {
                "include": [
                    {"local": "/.gitlab/ci/normal.yml", "rules": [{"if": NORMAL}]},
                    {
                        "local": "/.gitlab/ci/test-only.yml",
                        "rules": [
                            {"if": NORMAL, "when": "never"},
                            {"when": "always"},
                        ],
                    },
                ]
            }
        )
    )
    (root / ".gitlab/ci").mkdir(parents=True, exist_ok=True)
    (root / ".gitlab/ci/test-only.yml").write_text(
        yaml.safe_dump(
            {
                "include": [
                    {
                        "project": TEMPLATE_PROJECT,
                        "ref": "v1.7.0",
                        "file": "/test-only.yml",
                    }
                ],
                "test:integration": {
                    "services": [{"name": "redpandadata/redpanda:v24.3.1", "alias": "redpanda"}]
                },
            }
        )
    )


class TestScriptProfile:
    def test_without_compose(self, tmp_path: Path) -> None:
        write_contract(tmp_path)
        profile = test_profile.detect_directory(tmp_path)
        assert profile.local_runner == "session"
        assert profile.commands == {
            "unit": 'CI_PROJECT_DIR="$PWD" sh scripts/unittests.sh',
            "lint": 'CI_PROJECT_DIR="$PWD" sh scripts/lint.sh',
        }
        assert profile.gitlab is None
        assert not profile.start_dependencies

    def test_unknown_project_is_not_an_empty_profile(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="Compose"):
            test_profile.detect_directory(tmp_path)

    def test_compose_unchanged(self, tmp_path: Path) -> None:
        write_contract(tmp_path)
        (tmp_path / "compose.yml").write_text("services:\n  app:\n    image: example\n")
        profile = test_profile.detect_directory(tmp_path)
        assert profile.local_runner == "compose"
        assert profile.commands["integration"] == "sh /app/scripts/integrationtests.sh"

    def test_script_symlink_outside_checkout(self, tmp_path: Path) -> None:
        source = tmp_path / "repo"
        (source / "scripts").mkdir(parents=True)
        outside = tmp_path / "outside.sh"
        outside.write_text("exit 0")
        (source / "scripts/unittests.sh").symlink_to(outside)
        with pytest.raises(ValidationError):
            test_profile.detect_directory(source)


class TestKnownContract:
    @pytest.mark.parametrize("project", [None, "", "   ", "other/ci-templates"])
    def test_unconfigured_or_unknown_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str | None
    ) -> None:
        write_contract(tmp_path)
        if project is None:
            monkeypatch.delenv("TRACKER_GITLAB_TEMPLATE_PROJECT")
        else:
            monkeypatch.setenv("TRACKER_GITLAB_TEMPLATE_PROJECT", project)
        assert detect_test_only_contract(tmp_path) is None

    def test_configured_project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        write_contract(tmp_path)
        project = "custom/group/ci-templates"
        path = tmp_path / ".gitlab/ci/test-only.yml"
        document = yaml.safe_load(path.read_text())
        document["include"][0]["project"] = project
        path.write_text(yaml.safe_dump(document))
        monkeypatch.setenv("TRACKER_GITLAB_TEMPLATE_PROJECT", f" {project} ")
        assert detect_test_only_contract(tmp_path) is not None

    def test_router_with_spec_header_and_inputs(self, tmp_path: Path) -> None:
        write_contract(tmp_path)
        path = tmp_path / ".gitlab-ci.yml"
        document = yaml.safe_load(path.read_text())
        document["include"][0]["inputs"] = {"operation": "$[[ inputs.operation ]]"}
        path.write_text(
            "spec:\n  inputs:\n    operation:\n      default: normal\n---\n"
            + yaml.safe_dump(document)
        )
        assert detect_test_only_contract(tmp_path) is not None

    def test_standard_router_and_broker(self, tmp_path: Path) -> None:
        write_contract(tmp_path)
        detected = detect_test_only_contract(tmp_path)
        assert detected is not None
        assert detected.configuration_version == "test-only-v1.7.0"
        assert detected.checks.names("unit_lint") == ["test:unit", "lint"]
        assert detected.checks.names("integration") == ["test:integration"]
        assert detected.checks.preparation == ["build:test"]

    @pytest.mark.parametrize("override", [{"when": "never"}, {"rules": [{"when": "never"}]}])
    def test_integration_disabled(self, tmp_path: Path, override: dict[str, Any]) -> None:
        write_contract(tmp_path)
        path = tmp_path / ".gitlab/ci/test-only.yml"
        document = yaml.safe_load(path.read_text())
        document["test:integration"] = override
        path.write_text(yaml.safe_dump(document))
        detected = detect_test_only_contract(tmp_path)
        assert detected is not None and detected.checks.integration == []

    def test_missing_integration_script(self, tmp_path: Path) -> None:
        write_contract(tmp_path)
        (tmp_path / "scripts/integrationtests.sh").unlink()
        detected = detect_test_only_contract(tmp_path)
        assert detected is not None and detected.checks.integration == []

    @pytest.mark.parametrize(
        "case", ["extra_job", "normal_always", "test_route_missing", "extra_include"]
    )
    def test_non_test_only_root_is_not_detected(self, tmp_path: Path, case: str) -> None:
        write_contract(tmp_path)
        path = tmp_path / ".gitlab-ci.yml"
        document = yaml.safe_load(path.read_text())
        if case == "extra_job":
            document["other-job"] = {"script": "echo other"}
        elif case == "normal_always":
            document["include"][0]["rules"] = [{"when": "always"}]
        elif case == "test_route_missing":
            document["include"].pop()
        else:
            document["include"].append({"local": "other.yml"})
        path.write_text(yaml.safe_dump(document))
        assert detect_test_only_contract(tmp_path) is None

    @pytest.mark.parametrize(
        "case", ["version", "provider", "file", "disabled_build", "extra_job", "large", "alias"]
    )
    def test_unsupported_contract(self, tmp_path: Path, case: str) -> None:
        write_contract(tmp_path)
        path = tmp_path / ".gitlab/ci/test-only.yml"
        document = yaml.safe_load(path.read_text())
        if case in ("version", "provider", "file"):
            key, value = {
                "version": ("ref", "v1.8.0"),
                "provider": ("project", "other/templates"),
                "file": ("file", "/other.yml"),
            }[case]
            document["include"][0][key] = value
        elif case == "disabled_build":
            document["build:test"] = {"when": "never"}
        elif case == "extra_job":
            document["other-job"] = {"script": "echo other"}
        elif case == "large":
            path.write_text(" " * (MAX_CI_FILE_BYTES + 1))
            assert detect_test_only_contract(tmp_path) is None
            return
        elif case == "alias":
            path.write_text(path.read_text() + "test:unit: &reference {}\nlint: *reference\n")
            assert detect_test_only_contract(tmp_path) is None
            return
        path.write_text(yaml.safe_dump(document))
        assert detect_test_only_contract(tmp_path) is None

    def test_ci_symlink_outside_checkout(self, tmp_path: Path) -> None:
        source = tmp_path / "repo"
        write_contract(source)
        path = source / ".gitlab-ci.yml"
        outside = tmp_path / "outside.yml"
        path.rename(outside)
        path.symlink_to(outside)
        with pytest.raises(ValidationError):
            detect_test_only_contract(source)


@pytest.fixture
def remote_detection(monkeypatch: pytest.MonkeyPatch) -> tuple[Repository, AsyncMock]:
    async def clone(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        write_contract(Path(args[-1]))
        return 0, "", ""

    @asynccontextmanager
    async def environment(*args: Any) -> AsyncIterator[dict[str, str]]:
        yield {}

    project = AsyncMock(return_value={"id": 70})
    monkeypatch.setattr(test_profile, "_run_git", clone)
    monkeypatch.setattr(test_profile, "_deploy_key_env", environment)
    monkeypatch.setattr(
        test_profile,
        "gitlab_api_access",
        lambda _: GitlabApiAccess("https://gitlab.example", "test-token"),
    )
    monkeypatch.setattr(GitlabClient, "get_project", project)
    repository = Repository(
        name="any-name", git_url="https://gitlab.example/backend/analytics-ingest-service.git"
    )
    return repository, project


class TestRemoteDetection:
    async def test_real_project_id_and_no_save(
        self, remote_detection: tuple[Repository, AsyncMock]
    ) -> None:
        repository, project = remote_detection
        profile = await test_profile.detect_remote(
            repository=repository, branch="master", detect_gitlab=True
        )
        project.assert_awaited_once_with("backend/analytics-ingest-service")
        assert profile.gitlab is not None and profile.gitlab.project_id == 70
        assert profile.gitlab.configuration_version == "test-only-v1.7.0"
        assert profile.gitlab.jobs.names("unit_lint") == []
        assert profile.gitlab.test_only_jobs.names("integration") == ["test:integration"]
        assert repository.test_profile is None

    async def test_gitlab_opt_out(self, remote_detection: tuple[Repository, AsyncMock]) -> None:
        repository, project = remote_detection
        profile = await test_profile.detect_remote(
            repository=repository, branch="master", detect_gitlab=False
        )
        assert profile.gitlab is None and profile.local_runner == "session"
        project.assert_not_awaited()

    async def test_missing_api_access(
        self, remote_detection: tuple[Repository, AsyncMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repository, project = remote_detection
        monkeypatch.setattr(test_profile, "gitlab_api_access", lambda _: None)
        with pytest.raises(ValidationError, match="включите GitLab API"):
            await test_profile.detect_remote(
                repository=repository, branch="master", detect_gitlab=True
            )
        project.assert_not_awaited()
        assert repository.test_profile is None

    @pytest.mark.parametrize("project_id", [None, 0, -1, True, "70"])
    async def test_invalid_api_project_id(
        self, remote_detection: tuple[Repository, AsyncMock], project_id: Any
    ) -> None:
        repository, project = remote_detection
        project.return_value = {"id": project_id}
        with pytest.raises(ValidationError, match="Project ID"):
            await test_profile.detect_remote(
                repository=repository, branch="master", detect_gitlab=True
            )
        assert repository.test_profile is None


class TestDetectionApi:
    @pytest.mark.parametrize("enabled", [False, True])
    async def test_preview_does_not_save_profile(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        enabled: bool,
    ) -> None:
        detected = Profile(local_runner="session", commands={"unit": "true"})
        detect = AsyncMock(return_value=detected)
        monkeypatch.setattr("api.repositories.detect_remote", detect)
        before = await db_session.scalar(sa.select(sa.func.count()).select_from(Repository))
        response = await authed_client.post(
            "/repositories/test-profile/detect",
            json={
                "git_url": "https://gitlab.example/backend/service.git",
                "branch": "master",
                "detect_gitlab": enabled,
            },
        )
        assert response.status_code == 200
        assert response.json()["local_runner"] == "session"
        assert detect.call_args.kwargs["detect_gitlab"] is enabled
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(Repository)) == before

    @pytest.mark.parametrize("invalid", ["false", 1, None])
    async def test_detection_flag_is_boolean(
        self, authed_client: AsyncClient, invalid: Any
    ) -> None:
        response = await authed_client.post(
            "/repositories/test-profile/detect",
            json={
                "git_url": "https://gitlab.example/backend/service.git",
                "detect_gitlab": invalid,
            },
        )
        assert response.status_code == 422


class TestProjectIdDetection:
    async def test_independent_of_ci_and_clone(
        self, remote_detection: tuple[Repository, AsyncMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repository, project = remote_detection
        clone = AsyncMock(side_effect=AssertionError("Cloning is not required for Project ID"))
        monkeypatch.setattr(test_profile, "_run_git", clone)
        assert await test_profile.gitlab_project_id(repository) == 70
        project.assert_awaited_once_with("backend/analytics-ingest-service")
        clone.assert_not_awaited()

    async def test_api_does_not_save_profile(
        self, authed_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lookup = AsyncMock(return_value=70)
        monkeypatch.setattr("api.repositories.gitlab_project_id", lookup)
        before = await db_session.scalar(sa.select(sa.func.count()).select_from(Repository))
        response = await authed_client.post(
            "/repositories/gitlab-project",
            json={"git_url": "https://gitlab.example/backend/service.git"},
        )
        assert response.status_code == 200 and response.json() == {"project_id": 70}
        assert lookup.await_args is not None
        assert lookup.await_args.args[0].git_url == "https://gitlab.example/backend/service.git"
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(Repository)) == before

    async def test_missing_api_access(
        self, authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(test_profile, "gitlab_api_access", lambda _: None)
        response = await authed_client.post(
            "/repositories/gitlab-project",
            json={"git_url": "https://gitlab.example/backend/service.git"},
        )
        assert response.status_code == 422
        assert "GitLab API" in response.text

    async def test_requires_authentication(self, api_client: AsyncClient) -> None:
        response = await api_client.post(
            "/repositories/gitlab-project",
            json={"git_url": "https://gitlab.example/backend/service.git"},
        )
        assert response.status_code == 401
