"""Монтирование общего кода и изоляция файлов сессий чатов."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext

from services import docker_mounts
from services.chat_generation import output_permission
from services.chat_paths import repositories_directory, session_directory
from services.chat_session_container import build_chat_cli_env
from services.chat_workspace import RepositoryVersion
from services.session_container import SESSION_DOCKER_SPEC_ENV


class TestChatMounts:
    async def test_only_selected_shared_repositories_are_mounted_readonly(
        self, *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "files"))
        monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "config"))

        async def host_mount(root: Path) -> None:
            return None

        monkeypatch.setattr(docker_mounts, "resolve_root_mount", host_mount)
        chat_id = uuid.uuid4()
        shared = repositories_directory()
        (shared / "service").mkdir(parents=True)
        (shared / "other").mkdir()
        workspace = session_directory(chat_id)
        workspace.mkdir(parents=True)
        (workspace / "access_task.txt").write_text("test-only-credential")
        env, cwd, incoming, output = await build_chat_cli_env(
            chat_id=chat_id,
            repositories=[RepositoryVersion(uuid.uuid4(), "service", "abc123")],
            session_token="test-only-token",
            knowledge_mounts=[
                "--mount",
                "type=bind,src=/test/knowledge,dst=/workspace/knowledge/shared,readonly",
            ],
        )
        # До запуска Docker SDK создаёт процесс-обёртку на воркере с этим cwd.
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import os; print(os.getcwd())",
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        assert process.returncode == 0
        assert Path(stdout.decode().strip()) == cwd.resolve()
        args = json.loads(env[SESSION_DOCKER_SPEC_ENV])["docker_args"]
        mounts = [args[i + 1] for i, value in enumerate(args) if value == "--mount"]
        code = next(value for value in mounts if f"dst={cwd}/repositories/service" in value)
        assert code.endswith(",readonly")
        assert "type=bind,src=/test/knowledge,dst=/workspace/knowledge/shared,readonly" in mounts
        assert str((shared / "service").resolve()) in code
        assert all("/repositories/other" not in value for value in mounts)
        assert any(f"dst={cwd},readonly" in value for value in mounts)
        assert any(f"dst={output}" in value and not value.endswith(",readonly") for value in mounts)
        assert (workspace / "incoming").resolve() == incoming.resolve()
        assert (workspace / "output").resolve() == output.resolve()
        assert "test-only-credential" not in env[SESSION_DOCKER_SPEC_ENV]

        callback = output_permission(output, cwd, workspace=workspace)
        allowed = await callback(
            "Write", {"file_path": str(cwd / "output/result.txt")}, ToolPermissionContext()
        )
        denied = await callback(
            "Write",
            {"file_path": str(cwd / "repositories/service/code.txt")},
            ToolPermissionContext(),
        )
        assert isinstance(allowed, PermissionResultAllow)
        assert isinstance(denied, PermissionResultDeny)
        assert isinstance(
            await callback(
                "Write",
                {"file_path": "/workspace/knowledge/shared/rules.md"},
                ToolPermissionContext(),
            ),
            PermissionResultDeny,
        )
        assert isinstance(
            await callback("mcp__tracker-knowledge__write", {}, ToolPermissionContext()),
            PermissionResultAllow,
        )


class TestChatKubernetes:
    async def test_kubernetes_mounts(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "repos"))
        monkeypatch.setenv("CLAUDE_SESSIONS_ROOT", str(tmp_path / "sessions"))
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "files"))
        monkeypatch.setenv("TRACKER_SESSION_KUBERNETES_DIR", "/host/kubernetes")

        async def host_mount(root: Path) -> None:
            return None

        monkeypatch.setattr(docker_mounts, "resolve_root_mount", host_mount)
        env, _, _, _ = await build_chat_cli_env(
            chat_id=uuid.uuid4(), repositories=[], session_token="test"
        )
        args = json.loads(env[SESSION_DOCKER_SPEC_ENV])["docker_args"]
        assert "type=bind,src=/host/kubernetes/kubectl,dst=/usr/local/bin/kubectl,readonly" in args
        assert "KUBECONFIG=/opt/tracker-kubernetes/config" in args
        assert env["KUBECONFIG"] == "/opt/tracker-kubernetes/config"
        callback = output_permission(tmp_path / "output", tmp_path)
        assert isinstance(
            await callback("Bash", {"command": "kubectl get pods"}, ToolPermissionContext()),
            PermissionResultAllow,
        )
        assert isinstance(
            await callback("mcp__cluster__get_pods", {}, ToolPermissionContext()),
            PermissionResultAllow,
        )
