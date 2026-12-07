"""Контейнер чата: персональные шаблоны и общие репозитории только для чтения."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

from services.chat_paths import chat_workdir, repositories_directory, session_directory
from services.chat_workspace import RepositoryVersion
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
    kubernetes_args,
    kubernetes_env,
)
from services.slack_events import chat_artifact_dir
from services.task_artifacts import resolve_user_files_root
from services.task_workspace import resolve_repos_root


def chat_config_dir(chat_id: uuid.UUID) -> Path:
    directory = resolve_sessions_root() / "chats" / str(chat_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


async def build_chat_cli_env(
    *,
    chat_id: uuid.UUID,
    repositories: list[RepositoryVersion],
    session_token: str,
    knowledge_mounts: list[str] | None = None,
) -> tuple[dict[str, str], Path, Path, Path]:
    # SDK запускает обёртку на воркере с тем же cwd, что используется внутри Docker.
    cwd = chat_workdir(chat_id, create=True)
    workspace = session_directory(chat_id)
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "repositories").mkdir(exist_ok=True)
    config = chat_config_dir(chat_id)
    root = chat_artifact_dir(chat_id)
    incoming, output = root / "slack", root / "output"
    incoming.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    for name, target in (("incoming", incoming), ("output", output)):
        link = workspace / name
        if not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)
        elif link.resolve() != target.resolve():
            raise ValueError(f"Неверная ссылка каталога чата: {name}")
    prepare_go_directories(config)
    isolation = _isolation_args(chat_id, config)
    # Метка задачи используется уборщиком задач и не должна обозначать чат.
    isolation[1] = f"tracker.chat={chat_id}"
    args = [
        *isolation,
        *kubernetes_args(),
        *await mapped_mount_args(workspace, resolve_repos_root(), cwd, readonly=True),
        *await mapped_mount_args(incoming, resolve_user_files_root(), incoming, readonly=True),
        *await mapped_mount_args(output, resolve_user_files_root(), output, readonly=False),
        *await mount_args(config, resolve_sessions_root()),
        *(knowledge_mounts or []),
        "-w",
        str(cwd),
    ]
    for repository in repositories:
        (workspace / "repositories" / repository.name).mkdir(exist_ok=True)
        args.extend(
            await mapped_mount_args(
                repositories_directory() / repository.name,
                resolve_repos_root(),
                cwd / "repositories" / repository.name,
                readonly=True,
            )
        )
    spec = {
        "twg_authenticated": False,
        "name_prefix": f"tracker-chat-{chat_id}-",
        "docker_args": args,
        "image": os.environ.get(SESSION_IMAGE_ENV, DEFAULT_SESSION_IMAGE),
    }
    return (
        {
            **kubernetes_env(),
            SESSION_DOCKER_SPEC_ENV: json.dumps(spec),
            "ANTHROPIC_BASE_URL": os.environ.get(LLM_GATEWAY_URL_ENV, DEFAULT_LLM_GATEWAY_URL),
            "ANTHROPIC_AUTH_TOKEN": session_token,
        },
        cwd,
        incoming,
        output,
    )
