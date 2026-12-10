"""
Обработчик SSH и разрешённые миграции сохраняются после checkout старого кода.
"""

import ast
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.deploy_support import load_script
from tests.migration_support import run_alembic

ROOT = Path(__file__).resolve().parents[2]


class TestRuntime:
    def test_old_checkout(self, tmp_path: Path) -> None:
        module = load_script("install_deploy_runtime")
        root = tmp_path / "server"
        for name in module.FILES:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / name).read_bytes())
        key = tmp_path / "authorized_keys"
        other = 'command="/other/deploy.sh" ssh-ed25519 OTHER\n'
        key.write_text(f'command="{root}/deploy/ci_deploy.sh",no-pty ssh-ed25519 TEST\n' + other)
        module.install(root, key)
        assert f'command="{root}/.deploy/ci_deploy.sh"' in key.read_text()
        assert other in key.read_text()
        (root / "deploy/ci_deploy.sh").write_text("#!/bin/sh\nexit 2\n")
        (root / "scripts/deploy_notify.py").unlink()
        result = subprocess.run(
            ["bash", str(root / ".deploy/ci_deploy.sh")],
            env={"PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "capabilities"},
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "deploy-notifications-v1"
        (root / "backend/clients/telegram.py").unlink()
        result = subprocess.run(
            ["bash", str(root / ".deploy/ci_deploy.sh")],
            env={**os.environ, "SSH_ORIGINAL_COMMAND": "deploy-notify " + "a" * 40},
            input="{}",
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 1
        assert "Ошибка механизма деплоя" in result.stderr
        assert "Traceback" not in result.stderr

    def test_launcher_write_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        module = load_script("install_deploy_runtime")
        for name in module.FILES:
            target = tmp_path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / name).read_bytes())
        key = tmp_path / "authorized_keys"
        key.write_text(f'command="{tmp_path}/deploy/ci_deploy.sh" ssh-ed25519 TEST\n')
        module.install(tmp_path, key)
        launcher = tmp_path / module.LAUNCHER_FILE
        previous = launcher.read_bytes()
        write = Path.write_text

        def fail_write(path: Path, content: str) -> int:
            if path == launcher.with_suffix(".tmp"):
                with path.open("w"):
                    raise OSError("Ошибка записи")
            return write(path, content)

        monkeypatch.setattr(Path, "write_text", fail_write)
        with pytest.raises(OSError, match="Ошибка записи"):
            module.install(tmp_path, key)
        assert launcher.read_bytes() == previous
        assert f'command="{launcher}"' in key.read_text()


class TestMigrations:
    def test_incompatible_revision(self, tmp_path: Path) -> None:
        module = load_script("rollback_migrations")
        directory = tmp_path / "alembic/versions"
        directory.mkdir(parents=True)
        (directory / "base.py").write_text("revision='base'\ndown_revision=None\n")
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "База",
            ],
            check=True,
        )
        (directory / "unsafe.py").write_text("revision='unsafe'\ndown_revision='base'\n")
        with pytest.raises(ValueError, match="не объявлена"):
            module.compatible_files(tmp_path, "HEAD", ["unsafe"])

    async def test_old_alembic_and_orm(
        self,
        scratch_database: str,
        tmp_path: Path,
    ) -> None:

        run_alembic(scratch_database, "upgrade", "head")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.connect() as connection:
                expected_revisions = set(
                    await connection.scalars(text("SELECT version_num FROM alembic_version"))
                )
        finally:
            await engine.dispose()
        root = tmp_path / "server"
        root.mkdir()
        # Фикстура прежней версии не зависит от refs, истории или глубины checkout.
        for directory in ("backend", "alembic", "deploy", "scripts"):
            shutil.copytree(
                ROOT / directory,
                root / directory,
                ignore=shutil.ignore_patterns(
                    ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"
                ),
            )
        shutil.copy2(ROOT / ".gitignore", root / ".gitignore")
        # Снимок предыдущего main содержит журнал активности, но не миграцию чатов.
        scripts = ScriptDirectory.from_config(Config(str(ROOT / "backend/alembic.ini")))
        previous_versions = {
            Path(revision.path).name
            for revision in scripts.walk_revisions(base="base", head="f106a71c9201")
        }
        migrations: list[str] = []
        for path in (root / "alembic/versions").glob("*.py"):
            if path.name not in previous_versions:
                migrations.append(str(path.relative_to(root)))
                path.unlink()
        # Прежняя ORM не знает новые поля переписки и бюджета тестов.
        model = root / "backend/db/models/settings.py"
        source = model.read_text()
        removed_lines: set[int] = set()
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id
                in {
                    "chat_direct_history_days",
                    "test_memory_budget_mb",
                    "test_max_parallel_runs",
                    "test_build_cache_ttl_hours",
                }
            ):
                assert node.end_lineno is not None
                removed_lines.update(range(node.lineno, node.end_lineno + 1))
        assert removed_lines, "В фикстуре не найдены новые ORM-поля настроек"
        model.write_text(
            "".join(
                line
                for number, line in enumerate(source.splitlines(keepends=True), 1)
                if number not in removed_lines
            )
        )
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Тест",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Тест",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-qm", "Прежний код"], env=env, check=True
        )
        previous = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        for migration in migrations:
            shutil.copy2(ROOT / migration, root / migration)
        subprocess.run(["git", "-C", str(root), "add", *migrations], check=True)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-qm", "Совместимая миграция"], env=env, check=True
        )
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "-C", str(root), "branch", "-M", "main"], check=True)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)
        subprocess.run(["git", "-C", str(root), "push", "-q", "origin", "main"], check=True)
        env.update(
            INSTALL_DIR=str(root),
            UPDATE_TEST_REF=previous,
            REVIEW_INSTALL_SCRIPT=str(ROOT / "deploy/install.sh"),
            TEST_SCHEMA_REVISIONS="\n".join(sorted(expected_revisions)),
        )
        # Проверяется настоящий step_fetch_code; Docker подменяет только чтение ревизии.
        result = subprocess.run(
            [
                "bash",
                "-c",
                """source "$REVIEW_INSTALL_SCRIPT"
        docker() { printf '%s\n' "$TEST_SCHEMA_REVISIONS"; }
        UPDATE_REF="$UPDATE_TEST_REF"
        step_fetch_code
        """,
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (
            subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
            ).strip()
            == previous
        )
        assert all((root / migration).is_file() for migration in migrations)
        assert (
            subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"], text=True)
            == ""
        )
        # Старый entrypoint выполняет именно эту команду, без downgrade и без обхода Alembic.
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=root / "backend",
            env={**env, "DATABASE_URL": scratch_database},
            capture_output=True,
            check=True,
        )
        # ORM прежней версии также должен читать и обновлять настройки на новой схеме.
        old_orm_check = textwrap.dedent("""
    import asyncio
    from db.session import async_session_factory
    from services.system_settings import get_system_settings
    async def main() -> None:
        async with async_session_factory() as session:
            settings = await get_system_settings(session)
            assert not hasattr(settings, 'test_memory_budget_mb')
            assert not hasattr(settings, 'test_max_parallel_runs')
            assert not hasattr(settings, 'test_build_cache_ttl_hours')
            settings.jira_url = 'https://previous-version.example.com'
            await session.commit()
    asyncio.run(main())
    """)
        subprocess.run(
            [sys.executable, "-c", old_orm_check],
            cwd=root / "backend",
            env={**env, "DATABASE_URL": scratch_database},
            capture_output=True,
            check=True,
        )
        engine = create_async_engine(scratch_database)
        try:
            async with engine.connect() as connection:
                assert (
                    set(await connection.scalars(text("SELECT version_num FROM alembic_version")))
                    == expected_revisions
                )
                assert (
                    await connection.scalar(
                        text("SELECT deploy_telegram_enabled FROM system_settings")
                    )
                    is False
                )
                assert (
                    await connection.execute(
                        text(
                            "SELECT test_memory_budget_mb, test_max_parallel_runs, "
                            "test_build_cache_ttl_hours FROM system_settings"
                        )
                    )
                ).one() == (3072, 3, 24)
        finally:
            await engine.dispose()
