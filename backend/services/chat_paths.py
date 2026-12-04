"""Общие репозитории и постоянные рабочие каталоги чатов."""

from __future__ import annotations

import uuid
from pathlib import Path

from services.task_workspace import resolve_repos_root


def project_root() -> Path:
    return resolve_repos_root() / "chats"


def legacy_project_root() -> Path:
    return resolve_repos_root() / "chat-project"


def session_directory(chat_id: uuid.UUID) -> Path:
    return project_root() / "sessions" / str(chat_id)


def repositories_directory() -> Path:
    return project_root() / "repositories"


def chat_workdir(chat_id: uuid.UUID, *, create: bool = False) -> Path:
    """
    Стабильный путь внутри контейнера: прежние SDK-сессии продолжаются в своём cwd.
    """
    directory = legacy_project_root() / "workspaces" / str(chat_id)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory
