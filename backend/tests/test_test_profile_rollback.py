"""
Откат профиля общего образа сохраняет исполнение уже созданных проверок.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa
from asyncpg.exceptions import RaiseError  # type: ignore[import-untyped]
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from db.models.tasks import Task
from services.test_command_checks import create_command_run
from tests.test_test_command_checks import command_request
from tests.test_test_runs import configured_task as configured_task

ROOT = Path(__file__).resolve().parents[2]


def build_rollback_query(tmp_path: Path, supports_runner: bool) -> tuple[bool, str]:
    root = tmp_path / "old-code"
    services = root / "backend/services"
    services.mkdir(parents=True)
    (services / "test_profile_types.py").write_text(
        "failure_exit_codes = {}\n" + ("local_runner = 'compose'\n" if supports_runner else "")
    )
    for name in ("disk_cleanup", "docker_image_cleanup", "container_snapshot"):
        (services / f"{name}.py").touch()
    shutil.copytree(ROOT / "alembic/versions", root / "alembic/versions")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "Прежний код",
        ],
        check=True,
    )
    output = tmp_path / "rollback.sql"
    subprocess.run(
        [
            "bash",
            "-c",
            """
source "$ROLLBACK_SCRIPT"
docker() { printf '%s' "${@: -1}" > "$ROLLBACK_SQL"; }
if [ "$SUPPORTS_RUNNER" = "1" ]; then
  step_restore_test_profiles
else
  _reset_unknown_task_statuses HEAD HEAD
fi
""",
        ],
        env={
            **os.environ,
            "INSTALL_DIR": str(root),
            "ROLLBACK_SQL": str(output),
            "SUPPORTS_RUNNER": "1" if supports_runner else "0",
            "ROLLBACK_SCRIPT": str(ROOT / "deploy/install.sh"),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    return supports_runner, output.read_text() if output.exists() else ""


@pytest.fixture(params=[False, True])
def rollback_query(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[bool, str]:
    return build_rollback_query(tmp_path / "rollback", bool(request.param))


@pytest.fixture
def forward_query(tmp_path: Path) -> str:
    return build_rollback_query(tmp_path / "forward", True)[1]


async def execute_query(db: AsyncSession, query: str) -> None:
    connection = await db.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    assert driver is not None
    await driver.execute(query)
    await db.commit()


class TestProfileRollback:
    @pytest.mark.parametrize("runner", ["compose", "session"])
    async def test_rollback_and_upgrade(
        self,
        *,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        rollback_query: tuple[bool, str],
        forward_query: str,
        runner: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task, repository = configured_task
        original = {
            **(repository.test_profile or {}),
            "environment": {"TEST_FLAG": "preserve"},
            "gitlab": {"project_id": 77, "configuration_version": "test-only-v1.7.0"},
        }
        repository.test_profile = {**original, "local_runner": runner}
        await db_session.commit()
        monkeypatch.setenv("TRACKER_SESSION_IMAGE", "tracker-session:recorded")
        run = await create_command_run(
            db_session,
            task=task,
            request=command_request(repository, services=["redis"] if runner == "session" else []),
        )
        before = dict(run.profile)
        supports_runner, query = rollback_query
        await execute_query(db_session, query)
        await db_session.refresh(repository)
        await db_session.refresh(run)
        expected = (
            {**original, "local_runner": runner}
            if supports_runner
            else (None if runner == "session" else original)
        )
        assert repository.test_profile == expected
        assert run.profile == (
            before
            if supports_runner
            else {key: value for key, value in before.items() if key != "local_runner"}
        )
        if not supports_runner:
            backup = await db_session.scalar(
                sa.text(
                    "SELECT original_profile FROM deploy_test_profile_backups "
                    "WHERE repository_id = :id"
                ),
                {"id": repository.id},
            )
            assert backup == {**original, "local_runner": runner}
            # Повторный откат не должен заменить исходную резервную копию.
            await execute_query(db_session, query)
        await execute_query(db_session, forward_query)
        await db_session.refresh(repository)
        assert repository.test_profile == {**original, "local_runner": runner}
        assert (
            await db_session.scalar(sa.text("SELECT count(*) FROM deploy_test_profile_backups"))
            == 0
        )
        assert "ci_agent_execution_requested" not in run.profile
        if runner == "session":
            assert run.profile["runner_image"] == "tracker-session:recorded"
            assert run.profile["services"] == ["redis"]

    async def test_administrator_changes(
        self,
        configured_task: tuple[Task, Repository],
        db_session: AsyncSession,
        tmp_path: Path,
        forward_query: str,
    ) -> None:
        _, repository = configured_task
        repository.test_profile = {"local_runner": "session", "environment": {"FLAG": "original"}}
        await db_session.commit()
        _, query = build_rollback_query(tmp_path / "old", False)
        await execute_query(db_session, query)
        await db_session.refresh(repository)
        assert repository.test_profile is None
        changed = {"commands": {"unit": "true"}, "environment": {"FLAG": "new"}}
        repository.test_profile = changed
        await db_session.commit()
        with pytest.raises(RaiseError, match="Автоматическое восстановление"):
            async with db_session.begin_nested():
                await execute_query(db_session, forward_query)
        await db_session.refresh(repository)
        assert repository.test_profile == changed
        assert (
            await db_session.scalar(sa.text("SELECT count(*) FROM deploy_test_profile_backups"))
            == 1
        )
        backup = await db_session.scalar(
            sa.text(
                "SELECT original_profile FROM deploy_test_profile_backups "
                "WHERE repository_id = :id"
            ),
            {"id": repository.id},
        )
        assert backup == {"local_runner": "session", "environment": {"FLAG": "original"}}
