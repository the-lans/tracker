"""
`deploy/install.sh` (раздел 20.2, 20.4 ТЗ) с заглушками внешних команд.

Настоящие Docker, git и сеть не нужны: `docker`, `git`, `curl`, `sudo` и
пакетный менеджер подменены скриптами, которые пишут свои вызовы в журнал.
Проверяется, что и в каком порядке скрипт просит сделать.
"""

from __future__ import annotations

import gzip
import os
import re
import shutil
import subprocess
import tarfile
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy as sa
from asyncpg.exceptions import RaiseError  # type: ignore[import-untyped]

from db.models.enums import TaskStatus
from services.backup.bundle import AFTER_RESTORE_SQL_NAME
from services.backup.components import COMPONENTS
from services.backup.verify import SFTP_DB_ROLE_SQL
from services.gitlab_test_runs import create_gitlab_run
from services.local_full_checks import local_profile
from services.maintenance import MAINTENANCE_KEY
from services.periodic_tasks import NIGHT_DISPATCH_TASK
from services.task_status import SESSION_ACTIVE_STATUSES
from services.test_profile_types import TestExecutionProfile as ExecutionProfile
from services.test_profile_types import TestProfile as Profile
from services.test_runs import COMPOSE_RENDER_IMAGE
from tasks.celery_app import DISPATCH_READY_TASKS
from tasks.periodic import (
    archive_finished_tasks,
    cleanup_archived_task_artifacts,
    cleanup_archived_task_sessions,
    cleanup_finished_task_repositories,
    measure_volume_usage,
    purge_old_app_logs,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_INSTALL_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "install.sh"
_LEGACY_PROFILE_SCRIPT = Path(__file__).parent / "fixtures" / "legacy_test_profile_rollback.sh"
_CLEANUP_SCRIPT = _INSTALL_SCRIPT.with_name("cleanup.sh")
_SYSTEMD_UNITS = _INSTALL_SCRIPT.with_name("systemd")
# Системные утилиты, которые нужны скрипту и заглушкам. PATH теста состоит
# только из каталога заглушек: настоящий docker (на CI он в /usr/bin) не
# должен быть виден.
_SYSTEM_TOOLS = (
    "bash",
    "sh",
    "cat",
    "cp",
    "rm",
    "chmod",
    "install",
    "mktemp",
    "find",
    "sort",
    "tail",
    "gzip",
    "basename",
    "id",
    "sed",
    "grep",
    "openssl",
    "python3",
    "mkdir",
    "date",
    "head",
    "wc",
    "true",
)
_PREVIOUS_SHA = "1" * 40
_RETENTION_TASKS = (
    cleanup_archived_task_sessions,
    cleanup_archived_task_artifacts,
    purge_old_app_logs,
)
RETENTION_TASK_NAMES = ",".join(f"'{task.name}'" for task in _RETENTION_TASKS)
_TARGET_SHA = "2" * 40
_REDIS_PASSWORD = "redis-pass-from-env"

_DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
if [ "$1 $2" = "compose build" ]; then
  echo "build-mode bake=${COMPOSE_BAKE:-} parallel=${COMPOSE_PARALLEL_LIMIT:-}" >> "$STUB_LOG"
  [ -f "$STUB_DIR/fail-build" ] && exit 1
fi
if [ "$1 $2" = "compose version" ] && [ -f "$STUB_DIR/no-compose" ]; then
  exit 1
fi
if [ "$1 $2 $3 $4" = "compose exec -T postgres" ]; then
  cat > "$STUB_DIR/psql-input"
fi
case "$*" in
  *admission_lock*) [ -f "$STUB_DIR/legacy-admission" ] && exit 1 ;;
  *backup.sh*) [ -f "$STUB_DIR/fail-dump" ] && exit 1 ;;
  *seed_periodic_tasks*) [ -f "$STUB_DIR/fail-seed" ] && exit 1 ;;
  "compose up -d --no-deps --force-recreate caddy")
    [ -f "$STUB_DIR/fail-caddy-recreate" ] && exit 1 ;;
  *migrate_claude_sessions*) [ -f "$STUB_DIR/fail-migrate" ] && exit 1 ;;
  *"UPDATE tasks SET status"*) [ -f "$STUB_DIR/fail-reset" ] && exit 1 ;;
esac
if [ "$1" = "version" ]; then
  cat "$STUB_DIR/engine-version" 2>/dev/null || echo "27.3.1"
fi
case "$*" in
  "compose config") echo "name: tracker"; echo "services:" ;;
  "compose ps -q "*) echo "test-container" ;;
  "inspect --format "*Config.Hostname*) echo "test-host" ;;
  "inspect --format "*) echo "running:healthy" ;;
  # Том каталогов прежних LLM-аккаунтов: есть, пока лежит файл legacy-volume.
  "volume create "*) echo "$3" > "$STUB_DIR/legacy-volume" ;;
  "volume ls "*) cat "$STUB_DIR/legacy-volume" 2>/dev/null ;;
  "volume rm "*)
    [ -f "$STUB_DIR/fail-volume-rm" ] && exit 1
    rm -f "$STUB_DIR/legacy-volume" ;;
  "image prune"*|"builder prune"*) [ -f "$STUB_DIR/fail-prune" ] && exit 1 ;;
  *"redis-cli SET"*) echo "OK" ;;
  *"SELECT version_num FROM alembic_version"*) echo "e4ac0721df52" ;;
  *"backend python - count"*|*psql*)
    # Число живых сессий: по строке файла на опрос, последняя повторяется.
    if [ -s "$STUB_DIR/live-sessions" ]; then
      head -n 1 "$STUB_DIR/live-sessions"
      if [ "$(wc -l < "$STUB_DIR/live-sessions")" -gt 1 ]; then
        sed -i.bak 1d "$STUB_DIR/live-sessions"
      fi
    else
      echo 0
    fi
    ;;
esac
exit 0
"""
# Ведёт себя как git в установленном репозитории: HEAD, переход на коммит,
# проверка, что коммит входит в историю origin/main.
_GIT_STUB = f"""#!/bin/sh
echo "git $*" >> "$STUB_LOG"
case "$*" in
  *"rev-parse --verify"*) echo "{_TARGET_SHA}" ;;
  *"show "*":backend/services/test_profile_types.py"*)
    case "$*" in
      *" HEAD:"*) printf 'class TestProfile:\n    services: list\n' ;;
      *)
        if [ -f "$STUB_DIR/pre-full-runner" ]; then
          printf 'class TestProfile:\n    pass\nclass TestExecutionProfile:\n    services: list\n'
        else
          printf 'class TestProfile:\n    services: list\n'
        fi ;;
    esac ;;
  *"grep -q full_runner"*)
    case "$*" in
      *" HEAD "*) ;;
      *) [ -f "$STUB_DIR/pre-full-runner" ] && exit 1 ;;
    esac ;;
  *"grep -q local_commands"*)
    case "$*" in
      *" HEAD "*) ;;
      *)
        if [ -f "$STUB_DIR/pre-full-runner" ] || [ -f "$STUB_DIR/pre-local-commands" ]; then
          exit 1
        fi ;;
    esac ;;
  *"grep -q local_runner"*)
    case "$*" in
      *" HEAD "*) ;;
      *) [ -f "$STUB_DIR/pre-local-runner" ] && exit 1 ;;
    esac ;;
  *"grep -q failure_exit_codes"*) [ -f "$STUB_DIR/pre-exit-code-contract" ] && exit 1 ;;
  *"rev-parse HEAD"*) cat "$STUB_DIR/git-head" 2>/dev/null || echo "{_PREVIOUS_SHA}" ;;
  *"merge-base --is-ancestor"*) [ -f "$STUB_DIR/not-ancestor" ] && exit 1 ;;
  *"cat-file -e"*disk_cleanup.py*)
    [ -f "$STUB_DIR/pre-disk-cleanup-target" ] && exit 1 ;;
  *"cat-file -e"*docker_image_cleanup.py*)
    [ -f "$STUB_DIR/old-target" ] || [ -f "$STUB_DIR/pre-image-cleanup-target" ] && exit 1 ;;
  *"cat-file -e"*llm_limit_control*)
    [ -f "$STUB_DIR/old-target" ] || [ -f "$STUB_DIR/pre-limit-target" ] && exit 1 ;;
  *"cat-file -e"*events_and_library_links*)
    [ -f "$STUB_DIR/old-target" ] || [ -f "$STUB_DIR/pre-limit-target" ] \
      || [ -f "$STUB_DIR/pre-library-target" ] && exit 1 ;;
  *"cat-file -e"*task_archive*)
    [ -f "$STUB_DIR/old-target" ] || [ -f "$STUB_DIR/pre-limit-target" ] \
      || [ -f "$STUB_DIR/pre-library-target" ] || [ -f "$STUB_DIR/pre-archive-target" ] && exit 1 ;;
  *"cat-file -e"*test_log_retention.py*)
    [ -f "$STUB_DIR/pre-test-log-retention-target" ] && exit 1 ;;
  *"cat-file -e"*data_retention*)
    [ -f "$STUB_DIR/old-target" ] || [ -f "$STUB_DIR/pre-limit-target" ] \
      || [ -f "$STUB_DIR/pre-library-target" ] || [ -f "$STUB_DIR/pre-archive-target" ] \
      || [ -f "$STUB_DIR/pre-retention-target" ] && exit 1 ;;
  *"cat-file -e"*daily_plans*)
    [ -f "$STUB_DIR/old-target" ] || [ -f "$STUB_DIR/pre-limit-target" ] \
      || [ -f "$STUB_DIR/pre-library-target" ] || [ -f "$STUB_DIR/pre-archive-target" ] \
      || [ -f "$STUB_DIR/pre-retention-target" ] || [ -f "$STUB_DIR/pre-daily-target" ] && exit 1 ;;
  *"cat-file -e"*) [ -f "$STUB_DIR/old-target" ] && exit 1 ;;
  *"checkout --detach"*) for last; do :; done; echo "$last" > "$STUB_DIR/git-head" ;;
esac
exit 0
"""
_LOGGING_STUB = """#!/bin/sh
echo "{name} $*" >> "$STUB_LOG"
"""
# «Официальный установщик»: ставит docker в PATH, как это сделал бы get.docker.com.
_CURL_STUB = """#!/bin/sh
echo "curl $*" >> "$STUB_LOG"
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-o" ]; then
    printf 'cp "$STUB_DIR/docker.real" "$STUB_DIR/docker"\\nchmod +x "$STUB_DIR/docker"\\n' > "$2"
  fi
  shift
done
"""
_SUDO_STUB = """#!/bin/sh
# `sudo -n` без пароля: проверка права, не команда.
[ "$1" = "-n" ] && shift
exec "$@"
"""
_NO_SUDO_STUB = """#!/bin/sh
echo "sudo: a password is required" >&2
exit 1
"""
_APT_STUB = """#!/bin/sh
echo "apt-get $*" >> "$STUB_LOG"
rm -f "$STUB_DIR/no-compose"
if [ ! -x "$STUB_DIR/openssl" ]; then
  cp "$STUB_DIR/openssl.real" "$STUB_DIR/openssl"
  chmod +x "$STUB_DIR/openssl"
fi
"""


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


@pytest.fixture
def stubs(tmp_path: Path) -> Path:
    stub_dir = tmp_path / "stubs"
    stub_dir.mkdir()
    for tool in _SYSTEM_TOOLS:
        tool_path = shutil.which(tool)
        assert tool_path is not None, f"нет системной утилиты {tool}"
        (stub_dir / tool).symlink_to(tool_path)
    _write_executable(stub_dir / "docker", _DOCKER_STUB)
    _write_executable(stub_dir / "sleep", "#!/bin/sh\nexit 0\n")
    (stub_dir / "docker.real").write_text(_DOCKER_STUB)
    _write_executable(stub_dir / "git", _GIT_STUB)
    _write_executable(stub_dir / "curl", _CURL_STUB)
    _write_executable(stub_dir / "sudo", _SUDO_STUB)
    _write_executable(stub_dir / "apt-get", _APT_STUB)
    _write_executable(
        stub_dir / "openssl.real", f'#!/bin/sh\nexec {shutil.which("openssl")} "$@"\n'
    )
    (stub_dir / "os-release").write_text("ID=ubuntu\n")
    return stub_dir


@pytest.fixture
def install_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "opt-tracker"
    (directory / ".git").mkdir(parents=True)
    (directory / "scripts").mkdir()
    shutil.copy(_INSTALL_SCRIPT.parents[1] / "scripts/deploy_sessions.py", directory / "scripts")
    (directory / ".env.example").write_text("CLIPROXY_VERSION=v8.0.48\nCLIPROXY_API_KEY=\n")
    helper = directory / "backend/services/session_test_environment.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("# test environment operator utility\n")
    return directory


def _run_bash(
    script: str,
    *args: str,
    stubs: Path,
    install_dir: Path,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": str(stubs),
        "HOME": str(install_dir.parent),
        "INSTALL_DIR": str(install_dir),
        "STUB_DIR": str(stubs),
        "STUB_LOG": str(stubs / "calls.log"),
        "WAIT_IDLE_POLL_SECONDS": "0",
        "OS_RELEASE_FILE": str(stubs / "os-release"),
    }
    return subprocess.run(
        [str(stubs / "bash"), "-c", script, "install.sh", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _calls(stubs: Path) -> list[str]:
    log = stubs / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _assert_in_order(calls: list[str], expected: list[str]) -> None:
    """Каждый ожидаемый фрагмент — в вызове после предыдущего найденного."""
    position = -1
    for fragment in expected:
        position = next(
            (index for index in range(position + 1, len(calls)) if fragment in calls[index]),
            -1,
        )
        assert position >= 0, f"нет вызова «{fragment}» в нужном порядке: {calls}"


def _env(install_dir: Path) -> dict[str, str]:
    lines = (install_dir / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def _update(stubs: Path, install_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _run_bash(
        f'exec bash "{_INSTALL_SCRIPT}" "$@"',
        "--update",
        *args,
        stubs=stubs,
        install_dir=install_dir,
    )


def _make_restore_dir(tmp_path: Path, *, skip: str | None = None) -> Path:
    restore_dir = tmp_path / "transfer"
    restore_dir.mkdir()
    files: dict[str, Callable[[Path], object]] = {
        ".env": lambda path: path.write_text(
            _installed_env(
                SECRET_ENCRYPTION_KEY="старый-ключ",
                SFTP_DB_PASSWORD="",
                CLIPROXY_API_KEY="",
                CLIPROXY_MANAGEMENT_KEY="",
            ),
        ),
        "tracker-20261001T000000Z.sql.gz": lambda path: path.write_bytes(
            gzip.compress(b"-- old dump\n"),
        ),
        "tracker-20261019T000000Z.sql.gz": lambda path: path.write_bytes(
            gzip.compress(b"-- fresh dump\n"),
        ),
    }
    for name, write in files.items():
        if name != skip:
            write(restore_dir / name)
    for archive in (
        "task_repos.tar.gz",
        "user_files.tar.gz",
        "log_archive.tar.gz",
        "claude_sessions.tar.gz",
        "cliproxy_data.tar.gz",
        "claude_accounts.tar.gz",
        "sftp_host_keys.tar.gz",
    ):
        if archive != skip:
            with tarfile.open(restore_dir / archive, "w:gz"):
                pass
    return restore_dir


def _installed_env(**overrides: str) -> str:
    example = (_INSTALL_SCRIPT.parents[1] / ".env.example").read_text()
    values = {
        key: value or "test-value"
        for line in example.splitlines()
        if line and not line.startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    }
    values.update(overrides)
    return "".join(f"{key}={value}\n" for key, value in values.items())


class TestScriptSyntax:
    def test_valid(self) -> None:
        subprocess.run(["bash", "-n", str(_INSTALL_SCRIPT)], check=True)


class TestSharedConstants:
    """Скрипт и backend договариваются о ключе флага и статусах живых сессий."""

    def _value(self, stubs: Path, install_dir: Path, name: str) -> str:
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && printf %s "${name}"',
            stubs=stubs,
            install_dir=install_dir,
        )
        return result.stdout

    def test_maintenance_key(self, stubs: Path, install_dir: Path) -> None:
        assert self._value(stubs, install_dir, "MAINTENANCE_KEY") == MAINTENANCE_KEY

    def test_live_session_statuses(self, stubs: Path, install_dir: Path) -> None:
        raw = self._value(stubs, install_dir, "LIVE_SESSION_STATUSES")
        statuses = {item.strip("'") for item in raw.split(",")}
        assert statuses == {status.value for status in SESSION_ACTIVE_STATUSES}

    def test_pre_launch_statuses_migration(self, stubs: Path, install_dir: Path) -> None:
        """Откат сбрасывает именно статусы, добавленные указанной миграцией."""
        migration = self._value(stubs, install_dir, "PRE_LAUNCH_STATUSES_MIGRATION")
        raw = self._value(stubs, install_dir, "PRE_LAUNCH_STATUSES_ADDED")
        statuses = {item.strip("'") for item in raw.split(",")}
        source = (_INSTALL_SCRIPT.parents[1] / migration).read_text()
        assert all(f'"{status}"' in source for status in statuses)
        assert statuses == {
            TaskStatus.REFINING,
            TaskStatus.DEFINED,
            TaskStatus.READY,
            TaskStatus.NIGHT_WORKER,
        }

    @pytest.mark.parametrize(
        ("migration_variable", "variable", "constant"),
        [
            ("LIMIT_WAIT_MIGRATION", "LIMIT_WAIT_RESET", "_RESTORE_LIMIT_WAITS"),
            ("LIMIT_WAIT_MIGRATION", "LIMIT_SWITCH_REASONS_RESET", "_RESTORE_SWITCH_REASONS"),
            ("LIBRARY_LINKS_MIGRATION", "LIBRARY_CONTENT_RESET", "_RESTORE_LIBRARY_CONTENT"),
            ("LIBRARY_LINKS_MIGRATION", "GUIDE_URL_RESET", "_RESTORE_GUIDE_URL"),
            ("ARCHIVE_MIGRATION", "ARCHIVE_RESET", "_RESTORE_ARCHIVED"),
        ],
    )
    def test_downgrade_reset(
        self,
        stubs: Path,
        install_dir: Path,
        migration_variable: str,
        variable: str,
        constant: str,
    ) -> None:
        """Откат возвращает данные в значения прежней версии тем же запросом, что downgrade."""
        migration = self._value(stubs, install_dir, migration_variable)
        query = self._value(stubs, install_dir, variable)
        source = (_INSTALL_SCRIPT.parents[1] / migration).read_text()
        restore = re.search(rf"{constant} = \((.*?)\n\)", source, re.DOTALL)
        assert restore is not None
        assert query == "".join(re.findall(r'"(.*?)"', restore.group(1)))

    def test_backup_components(self, stubs: Path, install_dir: Path) -> None:
        """Архивы копии в S3 — ровно те, что распаковывает --restore (раздел 20.4)."""
        printed = {
            variable: _run_bash(
                f'source "{_INSTALL_SCRIPT}" && printf "%s\\n" "${{{variable}[@]}}"',
                stubs=stubs,
                install_dir=install_dir,
            ).stdout.split()
            for variable in ("RESTORE_ARCHIVES", "RESTORE_OPTIONAL_ARCHIVES")
        }
        names = {
            variable: {mapping.split(":")[0] for mapping in mappings}
            for variable, mappings in printed.items()
        }
        assert names["RESTORE_ARCHIVES"] == {
            component.name for component in COMPONENTS if component.required
        }
        assert names["RESTORE_OPTIONAL_ARCHIVES"] == {
            component.name for component in COMPONENTS if not component.required
        }

    def test_sftp_role_prelude(self, stubs: Path, install_dir: Path) -> None:
        """Проверка восстановления готовит БД так же, как --restore."""
        assert self._value(stubs, install_dir, "SFTP_DB_ROLE_SQL") == SFTP_DB_ROLE_SQL

    def test_after_restore_sql(self, stubs: Path, install_dir: Path) -> None:
        assert self._value(stubs, install_dir, "AFTER_RESTORE_SQL") == AFTER_RESTORE_SQL_NAME

    def test_monitoring_periodic_tasks(self, stubs: Path, install_dir: Path) -> None:
        """Откат удаляет периодическую задачу, которой нет у версии без мониторинга."""
        raw = self._value(stubs, install_dir, "MONITORING_PERIODIC_TASKS")
        names = {item.strip("'") for item in raw.split(",")}
        assert names == {measure_volume_usage.name}

    def test_archive_periodic_tasks(self, stubs: Path, install_dir: Path) -> None:
        """Откат удаляет периодические задачи архивации и очистки репозиториев."""
        raw = self._value(stubs, install_dir, "ARCHIVE_PERIODIC_TASKS")
        assert {item.strip("'") for item in raw.split(",")} == {
            archive_finished_tasks.name,
            cleanup_finished_task_repositories.name,
        }

    def test_queue_periodic_tasks(self, stubs: Path, install_dir: Path) -> None:
        """Откат удаляет ровно периодические задачи воркера очереди."""
        raw = self._value(stubs, install_dir, "QUEUE_PERIODIC_TASKS")
        assert {item.strip("'") for item in raw.split(",")} == {
            DISPATCH_READY_TASKS,
            NIGHT_DISPATCH_TASK,
        }


class TestRestore:
    @pytest.mark.parametrize("legacy_present", [False, True])
    def test_stream_restore_mounts_only_present_volumes(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
        legacy_present: bool,
    ) -> None:
        import json

        restore_dir = _make_restore_dir(tmp_path)
        for path in restore_dir.glob("*.tar.gz"):
            path.unlink()
        archive = tmp_path / "source.gpg"
        archive.write_bytes(b"fixture")
        (restore_dir / ".restore-archive").write_text(str(archive))
        (restore_dir / ".restore-stream.py").write_text("# fixture")
        (restore_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "components": [
                        {"name": "task_repos", "present": True},
                        {"name": "user_files", "present": True},
                        {"name": "log_archive", "present": True},
                        {"name": "cliproxy_data", "present": False},
                        {"name": "claude_accounts", "present": legacy_present},
                    ]
                }
            )
        )
        docker_stub = stubs / "docker"
        docker_stub.write_text(
            docker_stub.read_text().replace(
                'if [ "$1 $2" = "compose build" ]; then',
                'case "$*" in *"/restore/.restore-stream.py"*) cat >/dev/null; exit 0 ;; esac\n'
                'if [ "$1 $2" = "compose build" ]; then',
            )
        )
        _write_executable(stubs / "gpg", '#!/bin/sh\nfor arg do last="$arg"; done\ncat "$last"\n')
        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(restore_dir),
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        stream = next(call for call in calls if "/restore/.restore-stream.py" in call)
        assert "--clear-targets" in stream and "--skip-database" in stream
        assert "tracker_task_repos:/restore-target/task_repos" in stream
        assert (
            "tracker_claude_accounts:/restore-target/claude_accounts" in stream
        ) is legacy_present
        assert "tracker_cliproxy_data:/restore-target" not in stream
        assert not any("tar xzf" in call for call in calls)

    def test_steps_in_order(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        restore_dir = _make_restore_dir(tmp_path)

        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(restore_dir),
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        docker_calls = [call for call in _calls(stubs) if call.startswith("docker")]
        _assert_in_order(
            docker_calls,
            [
                "docker compose build",
                "docker compose up -d --wait postgres redis",
                "docker compose exec -T postgres",
                "task_repos.tar.gz",
                "user_files.tar.gz",
                "log_archive.tar.gz",
                "claude_sessions.tar.gz",
                "cliproxy_data.tar.gz",
                "sftp_host_keys.tar.gz",
                # Каталоги аккаунтов копии прежней версии — во временный том.
                "docker volume create tracker_claude_accounts",
                "-v tracker_claude_accounts:/data/claude-accounts -v",
                "docker compose run --rm backend alembic upgrade head",
                # Дамп прежней версии не знает новых периодических задач.
                "seed_periodic_tasks.py",
                "-v tracker_claude_accounts:/data/claude-accounts:ro backend python "
                "/app/scripts/migrate_claude_sessions.py",
                "docker compose up -d cliproxy llm-gateway backend worker session-worker"
                " test-worker backup-worker beat sftp frontend caddy backup",
                "docker volume rm tracker_claude_accounts",
            ],
        )
        # Восстановление — не обновление: образов прежней версии на сервере нет.
        assert not any(" prune " in call for call in docker_calls)
        # Администратор и allowlist — из дампа.
        assert not any("seed_admin" in call for call in docker_calls)
        # Роль SFTP-шлюза — до дампа: в нём есть права на неё (раздел 20.4).
        assert (stubs / "psql-input").read_text() == f"{SFTP_DB_ROLE_SQL}\n-- fresh dump\n"
        assert not any("checkout" in call for call in _calls(stubs))
        # Ключи старого сервера сохранены; пароль роли шлюза и ключи прокси
        # .env прежней версии не знал — они дописаны.
        env = _env(install_dir)
        assert env["SECRET_ENCRYPTION_KEY"] == "старый-ключ"
        assert len(env["SFTP_DB_PASSWORD"]) == 48
        assert len(env["CLIPROXY_MANAGEMENT_KEY"]) == 64
        # Volume ключа хоста у backend только для чтения, учётки прокси — только у прокси.
        for archive, service in [("sftp_host_keys", "sftp"), ("cliproxy_data", "cliproxy-init")]:
            [call] = [call for call in docker_calls if f"{archive}.tar.gz" in call]
            assert f"--entrypoint sh {service}" in call

    def test_after_restore_sql_follows_dump(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        """Копия из S3 закрывает запуск бэкапа, во время которого снят дамп."""
        restore_dir = _make_restore_dir(tmp_path)
        (restore_dir / AFTER_RESTORE_SQL_NAME).write_text("-- after restore\n")

        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(restore_dir),
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert (stubs / "psql-input").read_text() == (
            f"{SFTP_DB_ROLE_SQL}\n-- fresh dump\n-- after restore\n"
        )

    @pytest.mark.parametrize(
        "missing",
        [".env", "user_files.tar.gz", "log_archive.tar.gz"],
    )
    def test_incomplete_transfer(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
        missing: str,
    ) -> None:
        restore_dir = _make_restore_dir(tmp_path, skip=missing)

        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(restore_dir),
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode != 0
        assert missing in result.stdout
        assert _calls(stubs) == []

    @pytest.mark.parametrize("archive", ["claude_sessions.tar.gz", "cliproxy_data.tar.gz"])
    def test_optional_archive_missing(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
        archive: str,
    ) -> None:
        """Перенос с сервера другой версии: такого volume там не было."""
        restore_dir = _make_restore_dir(tmp_path, skip=archive)

        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(restore_dir),
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"{archive} нет в переносе" in result.stdout
        docker_calls = [call for call in _calls(stubs) if call.startswith("docker")]
        assert any("log_archive.tar.gz" in call for call in docker_calls)
        assert not any(archive in call for call in docker_calls)

    def test_without_legacy_accounts(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        """Копия текущей версии: каталогов аккаунтов нет — переносить нечего."""
        restore_dir = _make_restore_dir(tmp_path, skip="claude_accounts.tar.gz")

        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(restore_dir),
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "перенос истории сессий не нужен" in result.stdout
        docker_calls = [call for call in _calls(stubs) if call.startswith("docker")]
        assert not any(
            fragment in call
            for call in docker_calls
            for fragment in ("volume create", "volume rm", "migrate_claude_sessions")
        )

    def test_ref(self, tmp_path: Path, stubs: Path, install_dir: Path) -> None:
        """Копия из S3 восстанавливается на той версии кода, на которой снята."""
        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(_make_restore_dir(tmp_path)),
            "--ref",
            "abc1234",
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        _assert_in_order(
            _calls(stubs),
            [
                "fetch origin",
                "rev-parse --verify --quiet abc1234^{commit}",
                "merge-base --is-ancestor",
                f"checkout --detach {_TARGET_SHA}",
                "docker compose build",
                "docker compose exec -T postgres",
            ],
        )

    def test_ref_outside_main(self, tmp_path: Path, stubs: Path, install_dir: Path) -> None:
        (stubs / "not-ancestor").touch()

        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--restore",
            str(_make_restore_dir(tmp_path)),
            "--ref",
            "abc1234",
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode != 0
        assert "origin/main" in result.stdout
        assert not any(call.startswith("docker compose build") for call in _calls(stubs))

    def test_unknown_argument(self, stubs: Path, install_dir: Path) -> None:
        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--bogus",
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 2


class TestUpdate:
    """Раздел 20.6: обновление пересобирает все образы, в том числе вне compose."""

    @pytest.fixture(autouse=True)
    def installed(self, install_dir: Path) -> None:
        (install_dir / ".env").write_text(
            _installed_env(
                REDIS_PASSWORD=_REDIS_PASSWORD,
                CLIPROXY_VERSION="v1.0.0",
                CLIPROXY_API_KEY="",
                CLIPROXY_MANAGEMENT_KEY="",
                GIT_SHA=_PREVIOUS_SHA,
            ),
        )
        # Скрипт «полученного» коммита: заглушка git не меняет файлы.
        (install_dir / "deploy").mkdir()
        shutil.copy(_INSTALL_SCRIPT, install_dir / "deploy" / "install.sh")

    def test_caddy_config_rebound(self, stubs: Path, install_dir: Path) -> None:
        result = _update(stubs, install_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        _assert_in_order(
            calls,
            [
                "docker compose up -d cliproxy",
                "docker compose up -d --no-deps --force-recreate caddy",
                "inspect --format",
                "redis-cli DEL maintenance:deploy",
            ],
        )
        assert calls.count("docker compose up -d --no-deps --force-recreate caddy") == 1

    def test_caddy_failure_stops_update(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "fail-caddy-recreate").touch()
        result = _update(stubs, install_dir)
        assert result.returncode != 0
        assert not any("image prune" in call for call in _calls(stubs))
        assert "Обновление завершено" not in result.stdout

    def test_steps_in_order(self, stubs: Path, install_dir: Path) -> None:
        result = _update(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        _assert_in_order(
            calls,
            [
                "docker compose up -d --wait postgres redis",
                "redis-cli SET maintenance:deploy 1 EX 3600",
                "fetch origin",
                "rev-parse --verify --quiet origin/main^{commit}",
                f"merge-base --is-ancestor {_TARGET_SHA} origin/main",
                f"checkout --detach {_TARGET_SHA}",
                "docker compose build",
                "docker build --label tracker.image=runner -t tracker-runner-python:latest",
                "docker build --label tracker.image=runner -t tracker-runner-bash:latest",
                "docker build --label tracker.image=runner -t tracker-session:latest",
                "docker compose up -d --wait postgres redis",
                "redis-cli SET maintenance:deploy",
                "exec -T backup /usr/local/bin/backup.sh",
                "alembic upgrade head",
                "seed_periodic_tasks.py",
                "docker compose up -d cliproxy llm-gateway backend worker session-worker"
                " test-worker backup-worker beat sftp",
                "docker image prune -f --filter label=com.docker.compose.project=tracker",
                "docker image prune -f --filter label=tracker.image=runner",
                "redis-cli DEL maintenance:deploy",
            ],
        )
        # Тома прежних аккаунтов нет — переносить нечего.
        assert not any("migrate_claude_sessions" in call for call in calls)
        assert not any("seed_admin_allowlist" in call or "git clone" in call for call in calls)
        assert not any(_REDIS_PASSWORD in call for call in calls)
        assert not any("count(*) FROM tasks" in call for call in calls)
        env = _env(install_dir)
        assert (env["GIT_SHA"], env["CLIPROXY_VERSION"]) == (_TARGET_SHA, "v8.0.48")
        assert len(env["CLIPROXY_API_KEY"]) == 64
        assert (install_dir / ".env").read_text().count("SFTP_DB_PASSWORD=") == 1
        previous_ref = install_dir / ".deploy" / "previous_ref"
        assert previous_ref.read_text().strip() == _PREVIOUS_SHA
        assert sum("fetch origin" in call for call in calls) == 1
        assert "продолжает install.sh новой версии" in result.stdout

    @pytest.mark.parametrize(
        ("marker", "resumed"),
        [
            pytest.param("# TRACKER_UPDATE_FETCHED", True, id="новая версия продолжает"),
            pytest.param("", False, id="версия без продолжения"),
        ],
    )
    def test_fetched_script(
        self,
        stubs: Path,
        install_dir: Path,
        marker: str,
        resumed: bool,
    ) -> None:
        # Имя флага собирается по частям, чтобы метку содержал только marker.
        _write_executable(
            install_dir / "deploy" / "install.sh",
            f"#!/bin/sh\n{marker}\n"
            'eval "resume=\\${TRACKER_UPDATE_""FETCHED:-}"\n'
            'echo "fetched $* resume=$resume" >> "$STUB_LOG"\n',
        )

        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        fetched = [call for call in calls if call.startswith("fetched")]
        assert fetched == (["fetched --update --ref abc1234 resume=1"] if resumed else [])
        assert any("compose build" in call for call in calls) is not resumed
        # Флаг обслуживания снимает уже продолжившая версия.
        assert any("redis-cli DEL" in call for call in calls) is not resumed
        _assert_in_order(calls, ["checkout --detach", "fetched" if resumed else "compose build"])
        previous_ref = install_dir / ".deploy" / "previous_ref"
        assert previous_ref.read_text().strip() == _PREVIOUS_SHA

    def test_build_failure_unblocks(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "fail-build").touch()
        result = _update(stubs, install_dir)
        assert result.returncode != 0
        assert "продолжает install.sh новой версии" in result.stdout
        calls = _calls(stubs)
        _assert_in_order(calls, ["redis-cli SET", "compose build", "redis-cli DEL"])
        assert "redis-cli DEL maintenance:deploy" in calls[-1]
        assert not any("alembic upgrade" in call for call in calls)

    def test_serial_builds(self, stubs: Path, install_dir: Path) -> None:
        result = _run_bash(
            "export COMPOSE_BAKE=true COMPOSE_PARALLEL_LIMIT=8\n"
            f'exec bash "{_INSTALL_SCRIPT}" --update',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "build-mode bake=false parallel=1" in _calls(stubs)

    def test_ref(self, stubs: Path, install_dir: Path) -> None:
        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 0, result.stdout + result.stderr
        assert any("rev-parse --verify --quiet abc1234^{commit}" in call for call in _calls(stubs))

    def test_ref_outside_main(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "not-ancestor").touch()

        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 3
        assert "origin/main" in result.stdout
        calls = _calls(stubs)
        assert not any("checkout" in call or "compose build" in call for call in calls)
        assert "redis-cli DEL maintenance:deploy" in calls[-1]
        assert not (install_dir / ".deploy").exists()

    @pytest.mark.parametrize(
        ("target", "limit_reset", "pre_launch_reset", "library_reset", "archive_reset"),
        [
            pytest.param(
                "old-target",
                True,
                True,
                True,
                True,
                id="откат на версию без статусов до запуска",
            ),
            pytest.param(
                "pre-limit-target",
                True,
                False,
                True,
                True,
                id="откат на версию без ожидания лимита",
            ),
            pytest.param(
                "pre-library-target",
                False,
                False,
                True,
                True,
                id="откат на версию без ссылок на библиотеку",
            ),
            pytest.param(
                "pre-archive-target",
                False,
                False,
                False,
                True,
                id="откат на версию без архива задач",
            ),
            pytest.param(None, False, False, False, False, id="версия со всеми изменениями"),
        ],
    )
    def test_unknown_statuses_reset(
        self,
        stubs: Path,
        install_dir: Path,
        target: str | None,
        limit_reset: bool,
        pre_launch_reset: bool,
        library_reset: bool,
        archive_reset: bool,
    ) -> None:
        if target is not None:
            (stubs / target).touch()

        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        assert any("cat-file -e" in call for call in calls)
        resets_seen = [
            call
            for call in calls
            if "psql" in call and ("UPDATE tasks" in call or "UPDATE nodes" in call)
        ]
        assert len(resets_seen) == int(
            limit_reset or pre_launch_reset or library_reset or archive_reset,
        )
        reset = resets_seen[0] if resets_seen else ""
        assert ("FROM nodes AS library_items" in reset) is library_reset
        assert ("node[.]guide_url" in reset) is library_reset
        assert ("WHERE name IN ('measure_volume_usage')" in reset) is library_reset
        assert ("WHERE status::text = 'awaiting_limit'" in reset) is limit_reset
        assert ("UPDATE node_logs SET llm_switch_reason" in reset) is limit_reset
        assert ("UPDATE tasks SET status = 'new'" in reset) is pre_launch_reset
        if target == "old-target":
            assert "DELETE FROM periodic_tasks WHERE name = 'refresh_task_containers'" in reset
        assert ("status = archived_from_status" in reset) is archive_reset
        assert (
            "WHERE name IN ('archive_finished_tasks','cleanup_finished_task_repositories')" in reset
        ) is archive_reset
        if pre_launch_reset:
            assert "'refining','defined','ready','night_worker'" in reset
            assert "'dispatch_ready_tasks','dispatch_night_tasks'" in reset
            # Ждущие чата задачи сначала уходят в refining, затем — в new.
            assert reset.index("awaiting_limit") < reset.index("status = 'new'")
        if resets_seen:
            _assert_in_order(calls, ["checkout --detach", "cat-file -e", "UPDATE"])

    def test_test_log_retention_task_removed_on_rollback(
        self, stubs: Path, install_dir: Path
    ) -> None:
        (stubs / "pre-test-log-retention-target").touch()
        result = _update(stubs, install_dir, "--ref", "abc1234")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(
            "DELETE FROM periodic_tasks WHERE name = 'purge_old_test_logs'" in call
            for call in _calls(stubs)
            if "psql" in call
        )

    @pytest.mark.parametrize(
        ("target", "deleted"),
        [
            pytest.param("pre-retention-target", True, id="версия без сроков хранения"),
            pytest.param("pre-archive-target", True, id="версия без архива задач"),
            pytest.param(None, False, id="версия со всеми изменениями"),
        ],
    )
    def test_retention_periodic_tasks_deleted(
        self,
        stubs: Path,
        install_dir: Path,
        target: str | None,
        deleted: bool,
    ) -> None:
        if target is not None:
            (stubs / target).touch()

        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 0, result.stdout + result.stderr
        deletes = [
            call
            for call in _calls(stubs)
            if "psql" in call and f"WHERE name IN ({RETENTION_TASK_NAMES})" in call
        ]
        assert bool(deletes) is deleted

    @pytest.mark.parametrize(
        ("target", "deleted"),
        [
            pytest.param("pre-daily-target", True, id="версия без дейли"),
            pytest.param("pre-retention-target", True, id="версия без сроков хранения"),
            pytest.param(None, False, id="версия со всеми изменениями"),
        ],
    )
    def test_calendar_sync_deleted(
        self,
        stubs: Path,
        install_dir: Path,
        target: str | None,
        deleted: bool,
    ) -> None:
        if target is not None:
            (stubs / target).touch()

        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 0, result.stdout + result.stderr
        deletes = [
            call
            for call in _calls(stubs)
            if "psql" in call and "WHERE name IN ('sync_google_calendars')" in call
        ]
        assert bool(deletes) is deleted

    def test_failed_reset_restores_code(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "old-target").touch()
        (stubs / "fail-reset").touch()

        result = _update(stubs, install_dir, "--ref", "abc1234")

        assert result.returncode == 3
        assert "сервер не изменён" in result.stdout
        calls = _calls(stubs)
        _assert_in_order(
            calls,
            [
                f"checkout --detach {_TARGET_SHA}",
                "UPDATE tasks",
                f"checkout --detach {_PREVIOUS_SHA}",
            ],
        )
        assert not any("compose build" in call for call in calls)

    def test_waits_for_idle(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "live-sessions").write_text("2\n1\n0\n")

        result = _update(stubs, install_dir, "--wait-idle", "5")

        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        assert sum("backend python - count" in call for call in calls) == 4
        assert "redis-cli SET maintenance:deploy 1 EX 3900" in "\n".join(calls)
        _assert_in_order(calls, ["redis-cli SET", "backend python - count", "fetch origin"])

    def test_wait_idle_timeout(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "live-sessions").write_text("1\n")

        result = _update(stubs, install_dir, "--wait-idle", "0")

        assert result.returncode == 3
        assert "не завершились" in result.stdout
        calls = _calls(stubs)
        assert not any("fetch" in call or "compose build" in call for call in calls)
        assert "redis-cli DEL maintenance:deploy" in calls[-1]

    def test_requires_installation(self, stubs: Path, install_dir: Path) -> None:
        (install_dir / ".env").unlink()

        result = _update(stubs, install_dir)

        assert result.returncode != 0
        assert not any(call.startswith("docker") for call in _calls(stubs))

    def test_not_with_restore(self, tmp_path: Path, stubs: Path, install_dir: Path) -> None:
        result = _update(stubs, install_dir, "--restore", str(_make_restore_dir(tmp_path)))

        assert result.returncode == 2

    @pytest.mark.parametrize(
        "args",
        [
            ["--ref", "abc1234"],
            ["--wait-idle", "5"],
            ["--update", "--ref", "main;reboot"],
            ["--update", "--ref", "origin/main"],
            ["--update", "--wait-idle", "soon"],
        ],
        ids=["ref_without_update", "wait_without_update", "ref_injection", "ref_name", "minutes"],
    )
    def test_bad_arguments(self, stubs: Path, install_dir: Path, args: list[str]) -> None:
        result = _run_bash(
            f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            *args,
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 2
        assert _calls(stubs) == []

    def test_rollback_removes_unknown_profile_field(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "pre-exit-code-contract").touch()
        result = _update(stubs, install_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = "\n".join(_calls(stubs))
        assert "UPDATE repositories SET test_profile = test_profile - 'failure_exit_codes'" in calls
        assert "UPDATE test_runs SET profile = profile - 'failure_exit_codes'" in calls

    @pytest.mark.parametrize("resumed", [False, True])
    def test_profile_restore_order(
        self,
        stubs: Path,
        install_dir: Path,
        resumed: bool,
    ) -> None:
        prefix = "export TRACKER_UPDATE_FETCHED=1\n" if resumed else ""
        result = _run_bash(
            prefix + f'exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--update",
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        _assert_in_order(
            calls,
            [
                "alembic upgrade head",
                "deploy_test_profile_backups.original_profile",
                "up -d cliproxy llm-gateway backend",
            ],
        )
        if resumed:
            assert not any("fetch origin" in call for call in calls)

    def test_first_update_bypasses_migrating_entrypoint(
        self, stubs: Path, install_dir: Path
    ) -> None:
        (stubs / "legacy-admission").touch()
        result = _update(stubs, install_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_in_order(
            _calls(stubs),
            [
                "--no-deps -T --entrypoint python worker - stop test-container",
                "backup /usr/local/bin/backup.sh",
            ],
        )

    def test_update_recreates_sessions_in_order(self, stubs: Path, install_dir: Path) -> None:
        result = _update(stubs, install_dir, "--wait-idle", "5")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_in_order(
            _calls(stubs),
            [
                "backend python - count",
                "compose build",
                "backend python - count",
                "ps -q session-worker",
                "worker python - stop test-container",
                "backup /usr/local/bin/backup.sh",
                "compose up -d cliproxy",
                "redis-cli DEL",
                "backend python - recover",
            ],
        )

    def test_update_without_wait_never_interrupts_work(
        self, stubs: Path, install_dir: Path
    ) -> None:
        (stubs / "live-sessions").write_text("1\n")
        result = _update(stubs, install_dir)
        assert result.returncode == 3
        assert not any("worker - stop" in call or "fetch origin" in call for call in _calls(stubs))

    @pytest.mark.parametrize("failure", ["fail-dump", "fail-seed"])
    def test_failed_update_returns_session_worker(
        self, stubs: Path, install_dir: Path, failure: str
    ) -> None:
        (stubs / failure).touch()
        result = _update(stubs, install_dir)
        assert result.returncode != 0
        _assert_in_order(
            _calls(stubs),
            [
                "worker python - stop test-container",
                "backup /usr/local/bin/backup.sh",
                "compose start session-worker",
                "redis-cli DEL",
            ],
        )
        assert not any("python - recover" in call for call in _calls(stubs))

        assert not any(
            "compose up -d" in call and "session-worker" in call for call in _calls(stubs)
        )

    def test_compose_parser_is_prefetched_before_seed(self, stubs: Path, install_dir: Path) -> None:
        result = _update(stubs, install_dir)
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_in_order(
            _calls(stubs), [f"docker pull {COMPOSE_RENDER_IMAGE}", "seed_periodic_tasks.py"]
        )

    @pytest.mark.parametrize("supported", [True, False])
    def test_disk_registration_matches_worker(
        self, stubs: Path, install_dir: Path, supported: bool
    ) -> None:
        if not supported:
            (stubs / "pre-disk-cleanup-target").touch()
        result = _update(stubs, install_dir, "--ref", "abc1234")
        assert result.returncode == 0, result.stdout + result.stderr
        deleted = any(
            "DELETE FROM periodic_tasks WHERE name = 'monitor_disk_space'" in call
            for call in _calls(stubs)
            if "psql" in call
        )
        assert deleted is not supported

    @pytest.mark.parametrize("supported", [True, False])
    def test_registration_matches_worker(
        self, stubs: Path, install_dir: Path, supported: bool
    ) -> None:
        if not supported:
            (stubs / "pre-image-cleanup-target").touch()
        result = _update(stubs, install_dir, "--ref", "abc1234")
        assert result.returncode == 0, result.stdout + result.stderr
        deleted = any(
            "DELETE FROM periodic_tasks WHERE name = 'purge_unused_docker_images'" in call
            for call in _calls(stubs)
            if "psql" in call
        )
        assert deleted is not supported

    def test_refusal_prevents_new_services(self, stubs: Path, install_dir: Path) -> None:
        docker = stubs / "docker"
        code = docker.read_text()
        marker = 'echo "docker $*" >> "$STUB_LOG"'
        assert marker in code
        code = code.replace(
            marker,
            marker + '\ncase "$*" in *"Автоматическое восстановление"*) '
            'echo "Автоматическое восстановление остановлено" >&2; exit 1 ;; esac',
            1,
        )
        docker.write_text(code)
        result = _update(stubs, install_dir)
        assert result.returncode != 0
        assert "Автоматическое восстановление" in result.stderr
        assert not any("up -d cliproxy llm-gateway backend" in call for call in _calls(stubs))


# Чистка диска `deploy/cleanup.sh` после обновления и по таймеру (разделы 20.6, 17).
_CLEANUP_DOCKER_CALLS = (
    "docker builder prune -f --keep-storage 2GB",
    "docker container prune -f --filter until=24h --filter label!=com.docker.compose.project",
    "docker volume prune -f",
)


def _prune_calls(stubs: Path) -> list[str]:
    return [call for call in _calls(stubs) if call.startswith("docker") and " prune " in call]


class TestUpdateCleanup:
    """Раздел 20.6: после обновления — висячие образы, кеш сборки и том прежних аккаунтов."""

    @pytest.fixture(autouse=True)
    def installed(self, install_dir: Path) -> None:
        (install_dir / ".env").write_text(_installed_env(REDIS_PASSWORD=_REDIS_PASSWORD))
        (install_dir / "deploy").mkdir()
        shutil.copy(_INSTALL_SCRIPT, install_dir / "deploy" / "install.sh")
        shutil.copy(_CLEANUP_SCRIPT, install_dir / "deploy" / "cleanup.sh")

    def test_prune_only_dangling_tracker_images(self, stubs: Path, install_dir: Path) -> None:
        """Без -a: образ, на котором есть контейнер сессии или ноды, Docker не удаляет."""
        result = _update(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        prunes = _prune_calls(stubs)
        assert prunes == [
            "docker image prune -f --filter label=com.docker.compose.project=tracker",
            "docker image prune -f --filter label=tracker.image=runner",
            *_CLEANUP_DOCKER_CALLS,
        ]

    @pytest.mark.parametrize("limit", [None, "2GB"])
    def test_build_cache_cleaned_once(
        self, stubs: Path, install_dir: Path, limit: str | None
    ) -> None:
        prefix = f"export CLEANUP_BUILD_CACHE_MAX_STORAGE={limit}; " if limit else ""
        result = _run_bash(
            prefix + f'exec bash "{_INSTALL_SCRIPT}" --update',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert [call for call in _calls(stubs) if call.startswith("docker builder prune")] == [
            f"docker builder prune -f --keep-storage {limit or '2GB'}"
        ]

    def test_prune_failure_keeps_update(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "fail-prune").touch()

        result = _update(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "не удалось ограничить кеш сборки до 2GB" in result.stdout
        assert "Обновление завершено" in result.stdout
        _assert_in_order(_calls(stubs), ["builder prune", "redis-cli DEL maintenance:deploy"])

    def test_no_prune_after_failed_update(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "fail-seed").touch()

        result = _update(stubs, install_dir)

        assert result.returncode != 0
        assert _prune_calls(stubs) == []

    def test_legacy_volume_migrated_then_removed(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "legacy-volume").write_text("tracker_claude_accounts\n")

        result = _update(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        _assert_in_order(
            _calls(stubs),
            [
                "-v tracker_claude_accounts:/data/claude-accounts:ro backend python "
                "/app/scripts/migrate_claude_sessions.py",
                "docker compose up -d cliproxy llm-gateway backend",
                "docker volume rm tracker_claude_accounts",
                "docker image prune",
            ],
        )
        assert not (stubs / "legacy-volume").exists()

    def test_failed_migration_keeps_volume(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "legacy-volume").write_text("tracker_claude_accounts\n")
        (stubs / "fail-migrate").touch()

        result = _update(stubs, install_dir)

        assert result.returncode != 0
        assert not any("volume rm" in call for call in _calls(stubs))
        assert (stubs / "legacy-volume").exists()

    def test_volume_in_use_warns(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "legacy-volume").write_text("tracker_claude_accounts\n")
        (stubs / "fail-volume-rm").touch()

        result = _update(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "не удалён — повтор при следующем обновлении" in result.stdout


class TestPrepareEnv:
    """Ключи прокси генерируются один раз, версия прокси и коммит — из репозитория."""

    def test_values(self, stubs: Path, install_dir: Path) -> None:
        (install_dir / ".env").write_text(
            "CLIPROXY_API_KEY=keep\nCLIPROXY_VERSION=v1.0.0\nGIT_SHA=\n",
        )

        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_prepare_env_for_build',
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        env = _env(install_dir)
        assert (env["CLIPROXY_API_KEY"], env["CLIPROXY_VERSION"]) == ("keep", "v8.0.48")
        assert env["GIT_SHA"] == _PREVIOUS_SHA
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", env["DEPLOYED_AT"])
        assert env["CLIPROXY_MANAGEMENT_KEY"].isalnum()
        assert len(env["CLIPROXY_MANAGEMENT_KEY"]) == 64


class TestEnsureEnvValue:
    """Перенос со старого сервера: новые переменные дописываются, заданные — не трогаются."""

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ("SFTP_DB_PASSWORD=old\n", "SFTP_DB_PASSWORD=old\n"),
            ("SFTP_DB_PASSWORD=\n", "SFTP_DB_PASSWORD=new\n"),
            ("OTHER=1\n", "OTHER=1\nSFTP_DB_PASSWORD=new\n"),
        ],
        ids=["kept", "empty_filled", "appended"],
    )
    def test_value(
        self,
        stubs: Path,
        install_dir: Path,
        content: str,
        expected: str,
    ) -> None:
        env_file = install_dir / ".env"
        env_file.write_text(content)

        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && _ensure_env_value SFTP_DB_PASSWORD new',
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert env_file.read_text() == expected


class TestInstallDocker:
    def test_installs_engine_when_missing(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "docker").unlink()

        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_install_docker',
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "curl -fsSL https://get.docker.com" in _calls(stubs)[0]
        assert os.access(stubs / "docker", os.X_OK)

    def test_installs_compose_plugin(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "no-compose").touch()

        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_install_docker',
            stubs=stubs,
            install_dir=install_dir,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "apt-get install -y docker-compose-plugin" in _calls(stubs)


class TestDockerEngineVersion:
    """Раздел 20.2 п. 1: `volume-subpath` script-нод требует Docker Engine 26+."""

    @pytest.mark.parametrize(
        ("version", "ok"),
        [("26.0.0", True), ("29.5.2", True), ("25.0.5", False), ("garbage", False)],
        ids=["min", "new", "old", "unparsable"],
    )
    def test_check(self, stubs: Path, install_dir: Path, version: str, ok: bool) -> None:
        (stubs / "engine-version").write_text(f"{version}\n")

        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_install_docker',
            stubs=stubs,
            install_dir=install_dir,
        )

        assert (result.returncode == 0) is ok, result.stdout + result.stderr
        if not ok:
            assert "Docker Engine" in result.stdout + result.stderr


class TestSeedData:
    """Раздел 20.2 п. 8: начальные данные — до первого входа администратора."""

    def _run(self, stubs: Path, install_dir: Path) -> subprocess.CompletedProcess[str]:
        return _run_bash(
            f'source "{_INSTALL_SCRIPT}" && ADMIN_EMAIL=admin@example.com step_seed_data',
            stubs=stubs,
            install_dir=install_dir,
        )

    def test_seeds_both(self, stubs: Path, install_dir: Path) -> None:
        result = self._run(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        assert any("seed_admin_allowlist.py admin@example.com" in call for call in calls)
        assert any("seed_periodic_tasks.py" in call for call in calls)
        assert "после первого входа" not in result.stdout

    def test_periodic_seed_failure_stops_install(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "fail-seed").touch()

        result = self._run(stubs, install_dir)

        assert result.returncode != 0


class TestHostDependencies:
    def test_installs_missing_openssl(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "openssl").unlink()
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_install_host_dependencies',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "apt-get install -y git curl openssl ca-certificates python3" in _calls(stubs)
        assert os.access(stubs / "openssl", os.X_OK)

    @pytest.mark.parametrize("distro", ["almalinux", "rocky"])
    def test_rpm_docker_install(self, stubs: Path, install_dir: Path, distro: str) -> None:
        (stubs / "docker").unlink()
        (stubs / "os-release").write_text(f"ID={distro}\n")
        _write_executable(
            stubs / "dnf",
            '#!/bin/sh\necho "dnf $*" >> "$STUB_LOG"\n'
            'case "$*" in *docker-ce-cli*) cp "$STUB_DIR/docker.real" "$STUB_DIR/docker"; '
            'chmod +x "$STUB_DIR/docker";; esac\n',
        )
        _write_executable(stubs / "systemctl", _LOGGING_STUB.format(name="systemctl"))
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_install_docker',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        calls = _calls(stubs)
        _assert_in_order(
            calls,
            [
                "dnf install -y dnf-plugins-core",
                "dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo",
                "dnf install -y docker-ce docker-ce-cli containerd.io",
                "systemctl enable --now docker",
            ],
        )
        assert not any("get.docker.com" in call for call in calls)


class TestInvalidEnv:
    @pytest.mark.parametrize(
        "key", ["POSTGRES_PASSWORD", "GOOGLE_OAUTH_CLIENT_ID", "SESSION_SECRET_KEY"]
    )
    @pytest.mark.parametrize("value", ["", '""', "''"])
    def test_stops_before_build(
        self,
        stubs: Path,
        install_dir: Path,
        key: str,
        value: str,
    ) -> None:
        (install_dir / ".env").write_text(_installed_env(**{key: value}))
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_build_images',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode != 0
        assert key in result.stdout
        assert "test-value" not in result.stdout + result.stderr
        assert _calls(stubs) == []

    def test_failed_generator_does_not_write_empty_secret(
        self,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        (install_dir / ".env.example").write_text("SECRET_ENCRYPTION_KEY=\n")
        (stubs / "openssl").unlink()
        _write_executable(stubs / "openssl", "#!/bin/sh\nexit 1\n")
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_generate_env',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode != 0
        assert "SECRET_ENCRYPTION_KEY" in result.stdout
        assert not any("docker run" in call for call in _calls(stubs))
        assert (install_dir / ".env").stat().st_mode & 0o777 == 0o600


class TestCleanupScript:
    """`deploy/cleanup.sh`: чистка Docker, журнала и кеша пакетов."""

    def _run(self, stubs: Path, install_dir: Path) -> subprocess.CompletedProcess[str]:
        return _run_bash(
            f'exec bash "{_CLEANUP_SCRIPT}"',
            stubs=stubs,
            install_dir=install_dir,
        )

    def test_docker_steps(self, stubs: Path, install_dir: Path) -> None:
        result = self._run(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _prune_calls(stubs) == list(_CLEANUP_DOCKER_CALLS)

    def test_keeps_compose_containers_images_and_named_volumes(
        self,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        self._run(stubs, install_dir)

        calls = _calls(stubs)
        # Контейнеры compose — по метке; тома — без -a, только безымянные; образы не удаляются.
        assert any("label!=com.docker.compose.project" in call for call in calls)
        assert "docker volume prune -f" in calls
        assert not any("volume prune" in call and "-a" in call for call in calls)
        assert not any("image prune -a" in call for call in calls)

    def test_failed_step_does_not_stop_the_rest(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "fail-prune").touch()

        result = self._run(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert len(_prune_calls(stubs)) == len(_CLEANUP_DOCKER_CALLS)
        assert result.stdout.count("Предупреждение: не удалось") == 1
        assert "Чистка завершена" in result.stdout

    def _with_user(self, stubs: Path, uid: int) -> None:
        (stubs / "id").unlink()
        _write_executable(stubs / "id", f"#!/bin/sh\necho {uid}\n")
        _write_executable(stubs / "journalctl", _LOGGING_STUB.format(name="journalctl"))
        _write_executable(stubs / "dnf", _LOGGING_STUB.format(name="dnf"))

    def test_host_logs_and_package_cache_as_root(self, stubs: Path, install_dir: Path) -> None:
        self._with_user(stubs, 0)

        self._run(stubs, install_dir)

        calls = _calls(stubs)
        assert "journalctl --vacuum-size=200M" in calls
        assert "dnf clean packages" in calls

    def test_host_cleanup_skipped_without_root(self, stubs: Path, install_dir: Path) -> None:
        """Развёртывание идёт от `deploy` без sudo: журнал и кеш пакетов чистит таймер."""
        self._with_user(stubs, 1000)

        result = self._run(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "нужны права root" in result.stdout
        assert not any(call.startswith(("journalctl", "dnf")) for call in _calls(stubs))
        assert _prune_calls(stubs) == list(_CLEANUP_DOCKER_CALLS)

    def test_without_docker(self, stubs: Path, install_dir: Path) -> None:
        (stubs / "docker").unlink()

        result = self._run(stubs, install_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "docker не найден" in result.stdout


class TestCleanupTimer:
    """Таймер `systemd` ставится при обновлении и запускает чистку раз в сутки."""

    @pytest.fixture(autouse=True)
    def installed(self, install_dir: Path) -> None:
        (install_dir / ".env").write_text(_installed_env(REDIS_PASSWORD=_REDIS_PASSWORD))
        deploy = install_dir / "deploy"
        deploy.mkdir()
        shutil.copy(_INSTALL_SCRIPT, deploy / "install.sh")
        shutil.copy(_CLEANUP_SCRIPT, deploy / "cleanup.sh")
        shutil.copytree(_SYSTEMD_UNITS, deploy / "systemd")

    def _update_with_units(
        self,
        stubs: Path,
        install_dir: Path,
        unit_dir: Path,
    ) -> subprocess.CompletedProcess[str]:
        return _run_bash(
            f'export SYSTEMD_UNIT_DIR="{unit_dir}"; exec bash "{_INSTALL_SCRIPT}" "$@"',
            "--update",
            stubs=stubs,
            install_dir=install_dir,
        )

    def test_units_installed_and_enabled(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        _write_executable(stubs / "systemctl", _LOGGING_STUB.format(name="systemctl"))

        result = self._update_with_units(stubs, install_dir, unit_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        service = (unit_dir / "tracker-cleanup.service").read_text()
        assert f"ExecStart={install_dir}/deploy/cleanup.sh" in service
        assert "@INSTALL_DIR@" not in service
        assert "OnCalendar=" in (unit_dir / "tracker-cleanup.timer").read_text()
        _assert_in_order(
            _calls(stubs),
            ["systemctl daemon-reload", "systemctl enable --now tracker-cleanup.timer"],
        )

    def test_without_systemd(self, tmp_path: Path, stubs: Path, install_dir: Path) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()

        result = self._update_with_units(stubs, install_dir, unit_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "таймер чистки диска не установлен" in result.stdout
        assert list(unit_dir.iterdir()) == []

    def test_failed_enable_keeps_update(
        self,
        tmp_path: Path,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        _write_executable(stubs / "systemctl", "#!/bin/sh\nexit 1\n")

        result = self._update_with_units(stubs, install_dir, unit_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "таймер чистки диска не включён" in result.stdout
        assert "Обновление завершено" in result.stdout

    def test_without_root_rights(self, tmp_path: Path, stubs: Path, install_dir: Path) -> None:
        """
        Развёртывание от `deploy`: sudo без пароля нет — чистка Docker выполняется
        без него, а таймер не ставится и подсказывает разовую команду.
        """
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        _write_executable(stubs / "systemctl", _LOGGING_STUB.format(name="systemctl"))
        (stubs / "id").unlink()
        _write_executable(stubs / "id", "#!/bin/sh\necho 1000\n")
        _write_executable(stubs / "sudo", _NO_SUDO_STUB)

        result = self._update_with_units(stubs, install_dir, unit_dir)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "нужны права root" in result.stdout
        assert "step_install_cleanup_timer" in result.stdout
        assert list(unit_dir.iterdir()) == []
        assert not any(call.startswith("systemctl") for call in _calls(stubs))
        assert _prune_calls(stubs)[-len(_CLEANUP_DOCKER_CALLS) :] == list(_CLEANUP_DOCKER_CALLS)
        assert "Обновление завершено" in result.stdout


class TestTestEnvironmentUtility:
    def test_installs_operator_copy(self, stubs: Path, install_dir: Path) -> None:
        (install_dir / ".env").write_text(_installed_env())
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_build_images',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        source = install_dir / "backend/services/session_test_environment.py"
        target = install_dir / ".deploy/session_test_environment.py"
        assert target.read_bytes() == source.read_bytes()
        assert target.stat().st_mode & 0o777 == 0o755


class TestManagedDiskCleanup:
    @pytest.mark.parametrize("healthy", [True, False])
    def test_application_settings_override_host_fallback(
        self, stubs: Path, install_dir: Path, healthy: bool
    ) -> None:
        marker = "tracker-disk-managed" if healthy else ""
        _write_executable(
            stubs / "docker",
            (
                "#!/bin/sh\n"
                'echo "docker $*" >> "$STUB_LOG"\n'
                'case "$1" in\n'
                "ps) echo worker-id ;;\n"
                f'exec) echo "{marker}" ;;\n'
                "esac\n"
            ),
        )
        _write_executable(stubs / "timeout", '#!/bin/sh\nshift\nexec "$@"\n')
        result = _run_bash(
            f'source "{_CLEANUP_SCRIPT}"; clean_docker', stubs=stubs, install_dir=install_dir
        )
        assert result.returncode == 0
        assert bool(_prune_calls(stubs)) is not healthy


class TestDiskCleanupSharedLock:
    @pytest.mark.parametrize("held", [False, True])
    def test_host_does_not_prune_while_application_holds_lock(
        self, stubs: Path, install_dir: Path, held: bool
    ) -> None:
        import fcntl

        root = stubs / "lock-root" / ".disk-maintenance"
        root.mkdir(parents=True)
        _write_executable(
            stubs / "docker",
            (
                "#!/bin/sh\n"
                'echo "docker $*" >> "$STUB_LOG"\n'
                'case "$1" in\n'
                "ps) echo worker-id ;;\n"
                'inspect) echo "$STUB_DIR/lock-root" ;;\n'
                "esac\n"
            ),
        )
        _write_executable(stubs / "timeout", '#!/bin/sh\nshift\nexec "$@"\n')
        _write_executable(
            stubs / "flock",
            (
                "#!/bin/sh\n"
                "exec python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)'\n"
            ),
        )
        with (root / "cleanup.lock").open("a") as handle:
            if held:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = _run_bash(
                f'source "{_CLEANUP_SCRIPT}"; clean_docker', stubs=stubs, install_dir=install_dir
            )
        assert result.returncode == 0
        assert bool(_prune_calls(stubs)) is not held


class TestProfileRollback:
    @pytest.fixture(autouse=True)
    async def _isolate_backups(self, db_session: AsyncSession) -> AsyncIterator[None]:
        cleanup = sa.text(
            "DROP TABLE IF EXISTS deploy_full_test_profile_backups, deploy_test_profile_backups, "
            "deploy_test_service_profile_backups",
        )
        await db_session.execute(cleanup)
        await db_session.commit()
        try:
            yield
        finally:
            await db_session.rollback()
            await db_session.execute(cleanup)
            await db_session.commit()

    async def _execute_sql(
        self,
        *,
        env: SimpleNamespace,
        stubs: Path,
        install_dir: Path,
        command: str,
        script: Path = _INSTALL_SCRIPT,
    ) -> None:
        result = _run_bash(
            f'source "{script}" && {command}',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        connection = await env.db.connection()
        raw = await connection.get_raw_connection()
        await raw.driver_connection.execute((stubs / "query.sql").read_text())

    async def _assert_safe_refusal(
        self,
        *,
        env: SimpleNamespace,
        stubs: Path,
        install_dir: Path,
    ) -> None:
        async def snapshot() -> tuple[list[Any], list[Any], dict[str, list[Any]]]:
            repository = (
                await env.db.execute(
                    sa.text(
                        "SELECT id, test_profile FROM repositories ORDER BY id",
                    )
                )
            ).all()
            runs = (
                await env.db.execute(
                    sa.text(
                        "SELECT id, profile FROM test_runs ORDER BY id",
                    )
                )
            ).all()
            backups: dict[str, list[Any]] = {}
            for table in (
                "deploy_full_test_profile_backups",
                "deploy_test_profile_backups",
                "deploy_test_service_profile_backups",
            ):
                exists = await env.db.scalar(sa.text("SELECT to_regclass(:name)"), {"name": table})
                if exists:
                    backups[table] = (
                        await env.db.execute(
                            sa.text(f"SELECT * FROM {table} ORDER BY 1, 2"),
                        )
                    ).all()
            return repository, runs, backups

        before = await snapshot()
        for _ in range(2):
            with pytest.raises(RaiseError, match="Автоматическое восстановление") as error:
                async with env.db.begin_nested():
                    await self._execute_sql(
                        env=env,
                        stubs=stubs,
                        install_dir=install_dir,
                        command="step_restore_test_profiles",
                    )
            assert "резервные копии сохранены" in str(error.value)
            assert error.value.hint and "повторите обновление" in error.value.hint
            assert await snapshot() == before

    @pytest.mark.parametrize(
        "legacy_fields",
        [
            (),
            ("local_runner",),
            ("failure_exit_codes",),
            ("local_runner", "failure_exit_codes"),
        ],
    )
    @pytest.mark.parametrize("edited", [False, True])
    @pytest.mark.parametrize("session_runner", [False, True])
    async def test_preserves_profiles(
        self,
        *,
        stubs: Path,
        install_dir: Path,
        gitlab_environment: SimpleNamespace,
        edited: bool,
        legacy_fields: tuple[str, ...],
        session_runner: bool,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {
            **env.repository.test_profile,
            "full_runner": "gitlab",
            **({"local_runner": "session"} if session_runner else {}),
            "commands": {"unit": "printf unit", "lint": "printf lint"},
            "failure_exit_codes": {"unit": [1], "lint": [1]},
        }
        await env.db.commit()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        original_repository = dict(env.repository.test_profile)
        original_run = dict(run.profile)
        (stubs / "pre-full-runner").touch()
        for field in legacy_fields:
            (
                stubs
                / ("pre-local-runner" if field == "local_runner" else "pre-exit-code-contract")
            ).touch()
        # Записываем SQL настоящей функции установщика; внешних действий нет.
        (stubs / "docker").write_text(
            '#!/bin/sh\nfor argument do :; done\nprintf "%s" "$argument" > "$STUB_DIR/query.sql"\n'
        )
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && _reset_unknown_task_statuses '
            f'"{_TARGET_SHA}" "{_PREVIOUS_SHA}"',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        connection = await env.db.connection()
        raw = await connection.get_raw_connection()
        await raw.driver_connection.execute((stubs / "query.sql").read_text())
        await env.db.refresh(env.repository)
        await env.db.refresh(run)
        assert "full_runner" not in (env.repository.test_profile or {})
        assert "full_runner" not in run.profile and "local_commands" not in run.profile
        assert all(field not in run.profile for field in legacy_fields)
        if env.repository.test_profile is not None:
            Profile.model_validate(env.repository.test_profile)
        if edited:
            env.repository.test_profile = {
                **(env.repository.test_profile or {}),
                "commands": {"unit": "echo edited"},
            }
            await env.db.flush()
        if edited:
            await self._assert_safe_refusal(env=env, stubs=stubs, install_dir=install_dir)
            await env.db.refresh(env.repository)
            assert env.repository.test_profile["commands"] == {"unit": "echo edited"}
            return
        result = _run_bash(
            f'source "{_INSTALL_SCRIPT}" && step_restore_test_profiles',
            stubs=stubs,
            install_dir=install_dir,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        await raw.driver_connection.execute((stubs / "query.sql").read_text())
        await env.db.refresh(env.repository)
        await env.db.refresh(run)
        assert env.repository.test_profile == original_repository
        assert run.profile == original_run
        command = local_profile(ExecutionProfile.model_validate(run.profile), "unit_lint").commands[
            "unit_lint"
        ]
        assert "printf unit" in command and "printf lint" in command
        assert "GitLab TEST_PROFILE" not in command

    @pytest.mark.parametrize(
        "targets",
        [
            ((), ("local_runner",)),
            ((), ("failure_exit_codes",), ("local_runner", "failure_exit_codes")),
            (("local_runner",), ("local_runner", "failure_exit_codes")),
            ((), (), ("local_runner",)),
        ],
    )
    @pytest.mark.parametrize("edited", ["none", "repository", "execution"])
    async def test_successive_rollbacks(
        self,
        *,
        stubs: Path,
        install_dir: Path,
        gitlab_environment: SimpleNamespace,
        targets: tuple[tuple[str, ...], ...],
        edited: str,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {
            **env.repository.test_profile,
            "full_runner": "gitlab",
            "local_runner": "session",
            "commands": {"unit": "printf unit", "lint": "printf lint"},
            "failure_exit_codes": {"unit": [1], "lint": [1]},
        }
        await env.db.commit()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        original_repository, original_run = dict(env.repository.test_profile), dict(run.profile)
        (stubs / "pre-full-runner").touch()
        (stubs / "docker").write_text(
            '#!/bin/sh\nfor argument do :; done\nprintf "%s" "$argument" > "$STUB_DIR/query.sql"\n'
        )
        for index, fields in enumerate(targets):
            if index == 1:
                if edited == "repository":
                    env.repository.test_profile = {
                        **(env.repository.test_profile or {}),
                        "commands": {"unit": "echo edited"},
                    }
                elif edited == "execution":
                    run.profile = {**run.profile, "environment": {"CHANGED": "yes"}}
                await env.db.flush()
            for field in fields:
                marker = "pre-local-runner" if field == "local_runner" else "pre-exit-code-contract"
                (stubs / marker).touch()
            target = f"{index + 2:040x}"
            await self._execute_sql(
                env=env,
                stubs=stubs,
                install_dir=install_dir,
                command=f'_reset_unknown_task_statuses "{target}" "{_PREVIOUS_SHA}"',
            )
            await env.db.refresh(env.repository)
            await env.db.refresh(run)
        if edited != "none":
            await self._assert_safe_refusal(env=env, stubs=stubs, install_dir=install_dir)
            await env.db.refresh(env.repository)
            await env.db.refresh(run)
            if edited == "repository":
                profile = env.repository.test_profile
                if profile is None:
                    profile = await env.db.scalar(
                        sa.text(
                            "SELECT original_profile FROM deploy_test_profile_backups "
                            "WHERE repository_id = :id",
                        ),
                        {"id": env.repository.id},
                    )
                assert profile is not None and profile["commands"] == {"unit": "echo edited"}
            else:
                assert run.profile["environment"] == {"CHANGED": "yes"}
            return
        await self._execute_sql(
            env=env,
            stubs=stubs,
            install_dir=install_dir,
            command="step_restore_test_profiles",
        )
        await env.db.refresh(env.repository)
        await env.db.refresh(run)
        assert env.repository.test_profile == original_repository
        assert run.profile == original_run
        command = local_profile(ExecutionProfile.model_validate(run.profile), "unit_lint").commands[
            "unit_lint"
        ]
        assert "printf unit" in command and "printf lint" in command
        assert "GitLab TEST_PROFILE" not in command

    async def test_preserves_partial_schema_origin(
        self,
        stubs: Path,
        install_dir: Path,
        gitlab_environment: SimpleNamespace,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {
            **env.repository.test_profile,
            "full_runner": "gitlab",
            "local_runner": "session",
            "commands": {"unit": "printf unit", "lint": "printf lint"},
        }
        await env.db.commit()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        original = dict(run.profile)
        (stubs / "docker").write_text(
            '#!/bin/sh\nfor argument do :; done\nprintf "%s" "$argument" > "$STUB_DIR/query.sql"\n'
        )
        for index, marker in enumerate(("pre-local-commands", "pre-full-runner")):
            (stubs / marker).touch()
            target = f"{index + 2:040x}"
            await self._execute_sql(
                env=env,
                stubs=stubs,
                install_dir=install_dir,
                command=f'_reset_unknown_task_statuses "{target}" "{_PREVIOUS_SHA}"',
            )
        await self._execute_sql(
            env=env,
            stubs=stubs,
            install_dir=install_dir,
            command="step_restore_test_profiles",
        )
        await env.db.refresh(run)
        assert run.profile == original

    @pytest.mark.parametrize(
        "legacy_fields",
        [
            ("local_runner",),
            ("failure_exit_codes",),
            ("local_runner", "failure_exit_codes"),
        ],
    )
    async def test_old_installer_refuses_ambiguous_restore(
        self,
        *,
        stubs: Path,
        install_dir: Path,
        gitlab_environment: SimpleNamespace,
        legacy_fields: tuple[str, ...],
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {
            **env.repository.test_profile,
            "full_runner": "gitlab",
            "local_runner": "session",
            "commands": {"unit": "printf unit", "lint": "printf lint"},
            "failure_exit_codes": {"unit": [1]},
        }
        await env.db.commit()
        await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        (stubs / "pre-full-runner").touch()
        (stubs / "docker").write_text(
            '#!/bin/sh\nfor argument do :; done\nprintf "%s" "$argument" > "$STUB_DIR/query.sql"\n'
        )
        await self._execute_sql(
            env=env,
            stubs=stubs,
            install_dir=install_dir,
            command=f'_reset_unknown_task_statuses "{_TARGET_SHA}" "{_PREVIOUS_SHA}"',
        )
        for field in legacy_fields:
            marker = "pre-local-runner" if field == "local_runner" else "pre-exit-code-contract"
            (stubs / marker).touch()
        await self._execute_sql(
            env=env,
            stubs=stubs,
            install_dir=install_dir,
            script=_LEGACY_PROFILE_SCRIPT,
            command=f'_reset_unknown_task_statuses "{_PREVIOUS_SHA}" "{_TARGET_SHA}"',
        )
        await self._assert_safe_refusal(env=env, stubs=stubs, install_dir=install_dir)

    @pytest.mark.parametrize("manual_review", [False, True])
    @pytest.mark.parametrize("deleted_run", [False, True])
    async def test_repeated_success(
        self,
        *,
        stubs: Path,
        install_dir: Path,
        gitlab_environment: SimpleNamespace,
        manual_review: bool,
        deleted_run: bool,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {**env.repository.test_profile, "full_runner": "gitlab"}
        await env.db.commit()
        run = await create_gitlab_run(
            db=env.db,
            task=env.task,
            repository_id=env.repository.id,
            check="unit_lint",
            source="agent",
            idempotency_key=uuid.uuid4(),
        )
        original = dict(run.profile)
        (stubs / "pre-full-runner").touch()
        (stubs / "docker").write_text(
            '#!/bin/sh\nfor argument do :; done\nprintf "%s" "$argument" > "$STUB_DIR/query.sql"\n'
        )
        await self._execute_sql(
            env=env,
            stubs=stubs,
            install_dir=install_dir,
            command=f'_reset_unknown_task_statuses "{_TARGET_SHA}" "{_PREVIOUS_SHA}"',
        )
        if deleted_run:
            await env.db.delete(run)
            await env.db.flush()
        if manual_review:
            await env.db.refresh(env.repository)
            env.repository.test_profile = {
                **env.repository.test_profile,
                "commands": {"unit": "echo edited"},
            }
            await env.db.flush()
            await self._assert_safe_refusal(env=env, stubs=stubs, install_dir=install_dir)
            compatible = await env.db.scalar(
                sa.text(
                    "SELECT compatible_profile FROM deploy_full_test_profile_backups "
                    "WHERE entity = 'repositories' AND entity_id = :id",
                ),
                {"id": env.repository.id},
            )
            assert compatible is not None
            env.repository.test_profile = compatible
            await env.db.flush()
        for _ in range(2):
            await self._execute_sql(
                env=env,
                stubs=stubs,
                install_dir=install_dir,
                command="step_restore_test_profiles",
            )
        if not deleted_run:
            await env.db.refresh(run)
            assert run.profile == original
        assert (
            await env.db.scalar(sa.text("SELECT COUNT(*) FROM deploy_full_test_profile_backups"))
            == 0
        )

    async def test_legacy_edits_fail_safely(
        self,
        stubs: Path,
        install_dir: Path,
        gitlab_environment: SimpleNamespace,
    ) -> None:
        env = gitlab_environment
        env.repository.test_profile = {
            **env.repository.test_profile,
            "local_runner": "session",
            "commands": {"unit": "printf unit"},
        }
        await env.db.commit()
        (stubs / "pre-local-runner").touch()
        (stubs / "docker").write_text(
            '#!/bin/sh\nfor argument do :; done\nprintf "%s" "$argument" > "$STUB_DIR/query.sql"\n'
        )
        await self._execute_sql(
            env=env,
            stubs=stubs,
            install_dir=install_dir,
            script=_LEGACY_PROFILE_SCRIPT,
            command=f'_reset_unknown_task_statuses "{_PREVIOUS_SHA}" "{_TARGET_SHA}"',
        )
        await env.db.refresh(env.repository)
        assert env.repository.test_profile is None
        env.repository.test_profile = {"commands": {"unit": "echo edited"}}
        await env.db.flush()
        await self._assert_safe_refusal(env=env, stubs=stubs, install_dir=install_dir)
        await env.db.refresh(env.repository)
        assert env.repository.test_profile["commands"] == {"unit": "echo edited"}
