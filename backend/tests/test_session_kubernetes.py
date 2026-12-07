"""Необязательное подключение kubectl и kubeconfig к LLM-сессиям."""

import json
import uuid
from pathlib import Path

import pytest

from clients.agent_client import ClientCallbacks
from clients.claude_agent import TrackerSdkClient, build_claude_agent_options
from clients.codex_client import CodexClient
from clients.runtime_factory import RuntimeFactory
from services import docker_mounts
from services.session_container import (
    SESSION_DOCKER_SPEC_ENV,
    build_session_cli_env,
    kubernetes_args,
)


def test_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRACKER_SESSION_KUBERNETES_DIR", raising=False)
    assert kubernetes_args() == []


def test_credentials_mounted_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACKER_SESSION_KUBERNETES_DIR", "/etc/tracker/kubernetes")
    args = kubernetes_args()
    assert args == [
        "--mount",
        "type=bind,src=/etc/tracker/kubernetes/kubectl,dst=/usr/local/bin/kubectl,readonly",
        "--mount",
        "type=bind,src=/etc/tracker/kubernetes/config,dst=/opt/tracker-kubernetes/config,readonly",
        "-e",
        "KUBECONFIG=/opt/tracker-kubernetes/config",
    ]


def test_relative_path_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACKER_SESSION_KUBERNETES_DIR", "relative/path")
    with pytest.raises(ValueError, match="абсолютным"):
        kubernetes_args()


class TestKubernetesSessions:
    @pytest.mark.parametrize("enabled", [False, True])
    def test_provider_instructions(self, tmp_path: Path, enabled: bool) -> None:

        env = {"KUBECONFIG": "/opt/tracker-kubernetes/config"} if enabled else {}
        options = build_claude_agent_options(
            resume_session_id=None,
            cwd=str(tmp_path),
            permission_mode="default",
            mcp_servers={},
            claude_config_dir=str(tmp_path),
            enable_remote_control=False,
            cli_env=env,
        )
        system = options.system_prompt
        appended = system.get("append", "") if isinstance(system, dict) else system or ""
        assert isinstance(appended, str)
        assert ("Do not conclude that access is missing" in appended) is enabled
        factory = RuntimeFactory(TrackerSdkClient(options=options), ClientCallbacks())
        client = factory.create("codex")
        assert isinstance(client, CodexClient)
        assert ("KUBECONFIG" in client.runtime.config.instructions) is enabled

    async def test_task_config_and_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "sessions"))
        monkeypatch.setenv("TRACKER_SESSION_KUBERNETES_DIR", "/host/kubernetes")

        async def host_mount(_root: Path) -> None:
            return None

        monkeypatch.setattr(docker_mounts, "resolve_root_mount", host_mount)
        env = await build_session_cli_env(
            task_id=uuid.uuid4(),
            cwd=tmp_path / "repos/task",
            config_dir=tmp_path / "sessions/task",
            session_token="test-only",
        )
        assert env["KUBECONFIG"] == "/opt/tracker-kubernetes/config"
        args = json.loads(env[SESSION_DOCKER_SPEC_ENV])["docker_args"]
        assert (
            "type=bind,src=/host/kubernetes/config,dst=/opt/tracker-kubernetes/config,readonly"
            in args
        )
        assert "KUBECONFIG=/opt/tracker-kubernetes/config" in args
