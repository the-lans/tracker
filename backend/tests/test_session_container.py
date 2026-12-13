"""
Тесты контейнера сессии (раздел 19.3 ТЗ): обёртка `session_cli.py`, аргументы
`docker run` из `services/session_container.py` и уборка контейнеров без пульса.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tomllib
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import session_cli
from services import docker_mounts, session_container
from services.git_ops import GIT_IDENTITY_EMAIL, GIT_IDENTITY_NAME
from services.maintenance_tasks import purge_orphaned_session_containers
from services.session_container import (
    SESSION_CONTAINER_PREFIX,
    SESSION_DOCKER_SPEC_ENV,
    SESSION_TASK_LABEL,
    build_session_cli_env,
)
from services.session_heartbeat import beat

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tests.conftest import ContainerPrefixes

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_SESSION_DOCKERFILE = _BACKEND_DIR.parent / "runners" / "tracker-session" / "Dockerfile"
_SESSION_TOKEN = "session-token-value"
_WORKER_SECRETS = {
    "SECRET_ENCRYPTION_KEY": "encryption-key-value",
    "SESSION_SECRET_KEY": "session-key-value",
    "DATABASE_URL": "postgresql://tracker:pw@postgres/tracker",
    "REDIS_URL": "redis://:pw@redis:6379/0",
    "VAPID_PRIVATE_KEY": "vapid-key-value",
}


def _spec_env(task_id: uuid.UUID) -> dict[str, str]:
    spec = {
        "name_prefix": f"{SESSION_CONTAINER_PREFIX}{task_id}-",
        "docker_args": ["-w", "/data/repos/RR-1"],
        "image": session_container.DEFAULT_SESSION_IMAGE,
    }
    return {SESSION_DOCKER_SPEC_ENV: json.dumps(spec)}


class TestSessionCli:
    def test_forwards_only_cli_settings_by_name(self) -> None:
        environ = {
            **_WORKER_SECRETS,
            **_spec_env(uuid.uuid4()),
            "CLAUDE_CONFIG_DIR": "/data/claude-sessions/RR-1",
            "ANTHROPIC_BASE_URL": "https://example.com",
            "HTTPS_PROXY": "http://proxy.example.com:3128",
            "PATH": "/usr/bin",
        }

        command = session_cli.build_command([], environ)

        forwarded = [command[i + 1] for i, arg in enumerate(command) if arg == "-e"]
        assert forwarded == ["ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "HTTPS_PROXY"]
        assert not any(value in arg for arg in command for value in _WORKER_SECRETS.values())

    def test_cli_arguments_follow_image(self) -> None:
        task_id = uuid.uuid4()
        argv = ["--output-format", "stream-json", "--verbose"]

        command = session_cli.build_command(argv, _spec_env(task_id))

        assert command[:4] == ["docker", "run", "-i", "--rm"]
        assert command[command.index("--name") + 1].startswith(
            f"{SESSION_CONTAINER_PREFIX}{task_id}-"
        )
        image_at = command.index(session_container.DEFAULT_SESSION_IMAGE)
        assert command[image_at + 1 :] == ["claude", *argv]

    def test_without_spec_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(SESSION_DOCKER_SPEC_ENV, raising=False)

        with pytest.raises(SystemExit) as exc_info:
            session_cli.main()

        assert exc_info.value.code != 0


def _spec_image(spec: dict[str, Any]) -> str:
    return str(spec["image"])


def _networks(args: list[str]) -> list[str]:
    return [args[i + 1] for i, arg in enumerate(args) if arg == "--network"]


def _spec_network(spec: dict[str, Any]) -> str:
    [network] = _networks(spec["docker_args"])
    return network


@pytest.fixture
def session_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Корни каталогов задачи во временной директории; воркер — не в контейнере.
    """
    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "sessions"))

    async def not_in_container(_root: Path) -> None:
        return None

    monkeypatch.setattr(docker_mounts, "resolve_root_mount", not_in_container)


@pytest.mark.usefixtures("session_roots")
class TestSessionDockerArgs:
    async def _docker_args(
        self,
        tmp_path: Path,
        *,
        task_id: uuid.UUID,
        with_artifacts: bool,
    ) -> list[str]:
        env = await build_session_cli_env(
            task_id=task_id,
            cwd=tmp_path / "repos" / "RR-1",
            config_dir=tmp_path / "sessions" / "RR-1",
            session_token=_SESSION_TOKEN,
            artifacts_dir=tmp_path / "files" / "RR-1" if with_artifacts else None,
        )
        spec = json.loads(env[SESSION_DOCKER_SPEC_ENV])
        args: list[str] = spec["docker_args"]
        return args

    async def test_mounts_only_task_directories(self, tmp_path: Path) -> None:
        task_id = uuid.uuid4()
        config_dir = tmp_path / "sessions" / "RR-1"

        args = await self._docker_args(tmp_path, task_id=task_id, with_artifacts=True)

        mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "-v"]
        assert mounts == [
            f"{tmp_path}/repos/RR-1:{tmp_path}/repos/RR-1:rw",
            f"{tmp_path}/files/RR-1:{tmp_path}/files/RR-1:rw",
            f"{config_dir}:{config_dir}:rw",
        ]
        assert f"{SESSION_TASK_LABEL}={task_id}" in args
        # Одна сеть: `bridge` вместе с пользовательской сетью Docker не подключает.
        assert _networks(args) == ["tracker-llm-sessions"]
        assert args[-2:] == ["-w", f"{tmp_path}/repos/RR-1"]
        assert "--privileged" not in args
        assert not any("docker.sock" in arg for arg in args)

    async def test_isolation_flags(self, tmp_path: Path) -> None:
        """
        Раздел 19.3: пользователь воркера, лимиты, без привилегий и capabilities.
        """
        args = await self._docker_args(tmp_path, task_id=uuid.uuid4(), with_artifacts=False)

        assert args[args.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
        assert "--memory=4g" in args
        assert "--cpus=2.0" in args
        assert args[args.index("--cap-drop") + 1] == "ALL"
        assert args[args.index("--security-opt") + 1] == "no-new-privileges"
        assert args[args.index("--tmpfs") + 1] == "/tmp"
        assert "HOME=/tmp" in args
        # Кеши Go — в каталоге задачи на томе сессий, а не в tmpfs.
        config_dir = tmp_path / "sessions" / "RR-1"
        assert f"GOCACHE={config_dir}/go-cache" in args
        assert f"GOMODCACHE={config_dir}/go-mod" in args
        assert f"GOTMPDIR={config_dir}/go-tmp" in args
        assert (config_dir / "go-tmp").is_dir()

    @pytest.mark.parametrize(
        ("variable", "value", "read"),
        [
            (session_container.SESSION_IMAGE_ENV, "registry.example.com/session:1", _spec_image),
            (session_container.SESSION_LLM_NETWORK_ENV, "qa-llm-sessions", _spec_network),
        ],
        ids=["image", "llm_network"],
    )
    async def test_overrides_from_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        variable: str,
        value: str,
        read: Callable[[dict[str, Any]], str],
    ) -> None:
        monkeypatch.setenv(variable, value)

        env = await build_session_cli_env(
            task_id=uuid.uuid4(),
            cwd=tmp_path / "repos" / "RR-1",
            config_dir=tmp_path / "sessions" / "RR-1",
            session_token=_SESSION_TOKEN,
        )

        assert read(json.loads(env[SESSION_DOCKER_SPEC_ENV])) == value

    @pytest.mark.parametrize("network", ["bridge", "tracker-agents"])
    async def test_without_llm_network(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        network: str,
    ) -> None:
        monkeypatch.setenv(session_container.SESSION_LLM_NETWORK_ENV, "")
        monkeypatch.setenv(session_container.SESSION_NETWORK_ENV, network)

        args = await self._docker_args(tmp_path, task_id=uuid.uuid4(), with_artifacts=False)

        assert _networks(args) == [network]

    async def test_parent_fork_without_artifacts(self, tmp_path: Path) -> None:
        args = await self._docker_args(tmp_path, task_id=uuid.uuid4(), with_artifacts=False)

        assert [args[i + 1] for i, arg in enumerate(args) if arg == "-v"] == [
            f"{tmp_path}/repos/RR-1:{tmp_path}/repos/RR-1:rw",
            f"{tmp_path}/sessions/RR-1:{tmp_path}/sessions/RR-1:rw",
        ]

    @pytest.mark.parametrize(
        ("gateway_url", "expected"),
        [(None, "http://llm-gateway:8320"), ("http://qa-gateway:8320", "http://qa-gateway:8320")],
    )
    async def test_cli_talks_to_gateway(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        gateway_url: str | None,
        expected: str,
    ) -> None:
        if gateway_url is not None:
            monkeypatch.setenv(session_container.LLM_GATEWAY_URL_ENV, gateway_url)

        env = await build_session_cli_env(
            task_id=uuid.uuid4(),
            cwd=tmp_path / "repos" / "RR-1",
            config_dir=tmp_path / "sessions" / "RR-1",
            session_token=_SESSION_TOKEN,
        )

        assert (env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_AUTH_TOKEN"]) == (
            expected,
            _SESSION_TOKEN,
        )
        assert _SESSION_TOKEN not in env[SESSION_DOCKER_SPEC_ENV]


async def _run_in_session_image(
    tmp_path: Path,
    *,
    program: str,
    argv: list[str],
) -> tuple[int, str]:
    """
    Команда обёртки `session_cli.py` для настоящего образа `tracker-session`
    (как её запустит SDK), с секретами в окружении воркера; ``program`` —
    вместо CLI в образе, чтобы заглянуть внутрь контейнера.
    """
    repos_dir = tmp_path / "repos" / "RR-1"
    config_dir = tmp_path / "sessions" / "RR-1"
    artifacts_dir = tmp_path / "files" / "RR-1"
    for directory in (repos_dir, config_dir, artifacts_dir):
        directory.mkdir(parents=True)
    environ = {
        **os.environ,
        **_WORKER_SECRETS,
        **await build_session_cli_env(
            task_id=uuid.uuid4(),
            cwd=repos_dir,
            config_dir=config_dir,
            session_token=_SESSION_TOKEN,
            artifacts_dir=artifacts_dir,
        ),
        "CLAUDE_CONFIG_DIR": str(config_dir),
    }
    command = session_cli.build_command(argv, environ)
    command[command.index(session_container.DEFAULT_SESSION_IMAGE) + 1] = program
    process = await asyncio.create_subprocess_exec(
        *command,
        env=environ,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    assert process.returncode is not None
    return process.returncode, output.decode()


_CONTAINER_PROBE = """
env
echo "uid=$(id -u)"
echo "memory=$(cat /sys/fs/cgroup/memory.max)"
test -e /var/run/docker.sock && echo "docker-sock=present"
touch "$PWD/written-by-agent"
"""


_COMMIT_PROBE = """
git init -q -b main . && git commit -q --allow-empty -m "feat: probe"
echo "author=$(git log -1 --format='%an <%ae>')"
"""


@pytest.fixture
def without_llm_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сети `llm_sessions` вне compose нет — контейнер только во внешней сети."""
    monkeypatch.setenv(session_container.SESSION_LLM_NETWORK_ENV, "")


@pytest.mark.usefixtures("session_roots", "without_llm_network")
class TestSessionImage:
    """
    Образ `tracker-session` запускается обёрткой так, как это делает SDK (раздел 19.3).
    """

    async def test_cli_starts(self, tmp_path: Path) -> None:
        exit_code, output = await _run_in_session_image(
            tmp_path, program="claude", argv=["--version"]
        )

        assert exit_code == 0, output
        assert "Claude Code" in output

    async def test_container_isolation(self, tmp_path: Path) -> None:
        exit_code, output = await _run_in_session_image(
            tmp_path, program="sh", argv=["-c", _CONTAINER_PROBE]
        )

        assert exit_code == 0, output
        assert not any(value in output for value in _WORKER_SECRETS.values())
        assert not any(f"{name}=" in output for name in _WORKER_SECRETS)
        assert f"CLAUDE_CONFIG_DIR={tmp_path}/sessions/RR-1" in output
        assert f"ANTHROPIC_AUTH_TOKEN={_SESSION_TOKEN}" in output
        assert f"uid={os.getuid()}" in output
        assert f"memory={4 * 1024**3}" in output
        assert "docker-sock=present" not in output
        written = tmp_path / "repos" / "RR-1" / "written-by-agent"
        assert written.exists()
        assert written.stat().st_uid == os.getuid()

    async def test_agent_can_commit(self, tmp_path: Path) -> None:
        """Агент коммитит без своего git-конфига — идентичностью трекера."""
        exit_code, output = await _run_in_session_image(
            tmp_path, program="sh", argv=["-c", _COMMIT_PROBE]
        )

        assert exit_code == 0, output
        assert f"author={GIT_IDENTITY_NAME} <{GIT_IDENTITY_EMAIL}>" in output


@pytest.mark.parametrize(
    "package,argument",
    [
        ("claude-agent-sdk", "CLAUDE_AGENT_SDK_VERSION"),
        ("openai-codex", "CODEX_SDK_VERSION"),
    ],
)
def test_session_image_cli_matches_worker_sdk(package: str, argument: str) -> None:
    pyproject = tomllib.loads((_BACKEND_DIR / "pyproject.toml").read_text())
    pinned = next(
        dependency.split("==", 1)[1]
        for dependency in pyproject["project"]["dependencies"]
        if dependency.startswith(f"{package}==")
    )
    match = re.search(rf"^ARG {argument}=(\S+)$", _SESSION_DOCKERFILE.read_text(), re.MULTILINE)

    assert match is not None
    assert match.group(1) == pinned


async def _run_session_container(prefix: str, task_id: uuid.UUID) -> str:
    container_name = f"{prefix}{task_id}-{uuid.uuid4().hex[:6]}"
    process = await asyncio.create_subprocess_exec(
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        container_name,
        "--label",
        f"{SESSION_TASK_LABEL}={task_id}",
        "alpine",
        "sleep",
        "60",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await process.communicate()
    return container_name


class TestPurgeOrphanedSessionContainers:
    @pytest.mark.parametrize(
        ("alive", "purged"), [(True, False), (False, True)], ids=["alive", "orphaned"]
    )
    async def test_stops_only_without_heartbeat(
        self,
        redis_client: Redis,
        container_prefixes: ContainerPrefixes,
        alive: bool,
        purged: bool,
    ) -> None:
        task_id = uuid.uuid4()
        if alive:
            await beat(redis_client, task_id)
        container_name = await _run_session_container(container_prefixes.session, task_id)
        try:
            stopped = await purge_orphaned_session_containers(redis_client)
            assert (container_name in stopped) is purged
        finally:
            subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, check=False)
