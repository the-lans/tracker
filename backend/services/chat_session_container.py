"""Изолированный контейнер агента чата с неизменяемым снимком кода."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

from services.claude_config import resolve_sessions_root
from services.docker_mounts import mapped_mount_args, mount_args
from services.go_cache import prepare_go_directories
from services.session_container import (
    DEFAULT_LLM_GATEWAY_URL,
    DEFAULT_SESSION_IMAGE,
    LLM_GATEWAY_URL_ENV,
    SESSION_DOCKER_SPEC_ENV,
    SESSION_IMAGE_ENV,
    _isolation_args,
)
from services.slack_events import chat_artifact_dir
from services.task_artifacts import resolve_user_files_root
from services.task_workspace import resolve_repos_root


def chat_config_dir(chat_id: uuid.UUID) -> Path:
    directory = resolve_sessions_root() / "chats" / str(chat_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def chat_workdir(chat_id: uuid.UUID, *, create: bool = True) -> Path:
    directory = resolve_repos_root() / "chat-project" / "workspaces" / str(chat_id)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


async def build_chat_cli_env(
    *, chat_id: uuid.UUID, snapshot: Path, session_token: str
) -> tuple[dict[str, str], Path, Path, Path]:
    cwd = chat_workdir(chat_id)
    config = chat_config_dir(chat_id)
    root = chat_artifact_dir(chat_id)
    incoming, output = root / "slack", root / "output"
    incoming.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    prepare_go_directories(config)
    isolation = _isolation_args(chat_id, config)
    # Метка задачи используется уборщиком задач и не должна обозначать чат.
    isolation[1] = f"tracker.chat={chat_id}"
    args = [
        *isolation,
        *await mapped_mount_args(snapshot, resolve_repos_root(), cwd, readonly=True),
        *await mapped_mount_args(incoming, resolve_user_files_root(), incoming, readonly=True),
        *await mapped_mount_args(output, resolve_user_files_root(), output, readonly=False),
        *await mount_args(config, resolve_sessions_root()),
        "-w",
        str(cwd),
    ]
    spec = {
        "twg_authenticated": False,
        "name_prefix": f"tracker-chat-{chat_id}-",
        "docker_args": args,
        "image": os.environ.get(SESSION_IMAGE_ENV, DEFAULT_SESSION_IMAGE),
    }
    return (
        {
            SESSION_DOCKER_SPEC_ENV: json.dumps(spec),
            "ANTHROPIC_BASE_URL": os.environ.get(LLM_GATEWAY_URL_ENV, DEFAULT_LLM_GATEWAY_URL),
            "ANTHROPIC_AUTH_TOKEN": session_token,
        },
        cwd,
        incoming,
        output,
    )
