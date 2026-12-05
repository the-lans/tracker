"""
Очистка временной Git-авторизации при проверке защищённых Docker-образов.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from db.models.repositories import Repository
from services import docker_image_protection as protection
from services.git_ops import _deploy_key_env
from tests.factories import build_git_credential

_CHILD_PROFILE = """
import asyncio
import json
from pathlib import Path
from services import docker_image_protection as protection
from db.models.repositories import Repository
from tests.factories import build_git_credential

async def clone(*args, cwd, env):
    helper = Path(env['GIT_ASKPASS'])
    print(json.dumps({'secret': str(helper.parent / 'secret')}), flush=True)
    await asyncio.sleep(60)

async def main():
    protection._run_git = clone
    repository = Repository(
        name='app', git_url='https://git.example.com/org/repo.git',
        default_branch='main', git_credential=build_git_credential(),
        test_profile={'service': 'app'},
    )
    await protection.profile_images(repository)

asyncio.run(main())
"""


@pytest.fixture
def credential_repository() -> Repository:
    return Repository(
        name="app",
        git_url="https://git.example.com/org/repo.git",
        default_branch="main",
        git_credential=build_git_credential(),
        test_profile={"service": "app"},
    )


class TestProfileCredentials:
    async def test_hard_kill_recovered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repositories = tmp_path / "repos"
        system_tmp = tmp_path / "system-tmp"
        system_tmp.mkdir()
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(repositories))
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _CHILD_PROFILE,
            env={**os.environ, "TMPDIR": str(system_tmp)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            assert process.stdout is not None
            async with asyncio.timeout(15):
                line = await process.stdout.readline()
            assert line, "Дочерний процесс не дошёл до клонирования"
            secret = Path(json.loads(line)["secret"])
            assert secret.is_file()
            process.kill()
            await process.wait()
            assert secret.is_file()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        await protection.purge_profile_staging()
        assert not secret.exists()
        assert not list(system_tmp.iterdir())
        assert not list((repositories / protection.PROFILE_STAGING_DIRECTORY).iterdir())

    @pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
    async def test_normal_exit_removes_credentials(
        self,
        outcome: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        credential_repository: Repository,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        observed: list[Path] = []

        async def clone(*args: str, cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
            secret = Path(env["GIT_ASKPASS"]).parent / "secret"
            assert secret.is_file()
            assert secret.is_relative_to(cwd)
            assert secret.stat().st_mode & 0o777 == 0o600
            observed.append(secret)
            if outcome == "cancel":
                raise asyncio.CancelledError
            if outcome == "error":
                raise RuntimeError("Ошибка клонирования")
            Path(args[-1]).mkdir()
            return 0, "", ""

        monkeypatch.setattr(protection, "_run_git", clone)
        monkeypatch.setattr(
            protection, "render_snapshot_images", AsyncMock(return_value={"app:current"})
        )
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await protection.profile_images(credential_repository)
        elif outcome == "error":
            with pytest.raises(RuntimeError, match="Ошибка клонирования"):
                await protection.profile_images(credential_repository)
        else:
            assert await protection.profile_images(credential_repository) == {"app:current"}
        assert observed and all(not path.exists() for path in observed)
        assert not list((tmp_path / protection.PROFILE_STAGING_DIRECTORY).iterdir())

    async def test_other_git_operation_keeps_credentials(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_repository: Repository
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        abandoned = tmp_path / protection.PROFILE_STAGING_DIRECTORY / "profile-abandoned"
        abandoned.mkdir(parents=True)
        (abandoned / "secret").write_text("фиктивный секрет")
        async with _deploy_key_env(credential_repository) as environment:
            secret = Path(environment["GIT_ASKPASS"]).parent / "secret"
            await protection.purge_profile_staging()
            assert secret.is_file()
            assert not abandoned.exists()
        assert not secret.exists()
