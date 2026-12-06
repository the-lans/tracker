#!/usr/bin/env python3
"""
Обёртка ``cli_path`` Claude Agent SDK (раздел 19.3 ТЗ, решение №22 плана):
запускает Claude Code CLI в одноразовом контейнере сессии, а не в контейнере
воркера.

SDK вызывает её так же, как сам CLI, — с аргументами CLI и окружением
воркера плюс `ClaudeAgentOptions.env`. Аргументы `docker run` (монтирование,
лимиты, сеть) собирает воркер (`services/session_container.py`) и передаёт
JSON в `TRACKER_SESSION_DOCKER_SPEC`. В контейнер переходят только
переменные из белого списка — по имени (`-e NAME`), значение берёт клиент
Docker из окружения обёртки, в командную строку оно не попадает.

Только стандартная библиотека: модуль запускается как отдельная программа.
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from collections.abc import Mapping, Sequence
from typing import NoReturn

DOCKER_SPEC_ENV = "TRACKER_SESSION_DOCKER_SPEC"
_FORWARDED_PREFIXES = ("CLAUDE_", "ANTHROPIC_")
_FORWARDED_NAMES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"},
)
_CLI_COMMAND = "claude"
_CODEX_ENV_NAMES = frozenset(
    {"CODEX_HOME", "TRACKER_LLM_TOKEN", "TRACKER_POLICY_SOCKET", "TRACKER_POLICY_TOKEN"}
)
_USAGE_EXIT_CODE = 2
_INSTANCE_ID_LENGTH = 12


def forwarded_env_names(environ: Mapping[str, str]) -> list[str]:
    """Настройки CLI и SDK и прокси; секреты сервера под эти имена не попадают."""
    codex = environ.get("TRACKER_SESSION_EXECUTABLE") == "codex"
    return sorted(
        name
        for name in environ
        if name in _FORWARDED_NAMES
        or (
            name in _CODEX_ENV_NAMES or bool(re.fullmatch(r"TRACKER_MCP_HEADER_\d+", name))
            if codex
            else name.startswith(_FORWARDED_PREFIXES)
        )
    )


def build_command(argv: Sequence[str], environ: Mapping[str, str]) -> list[str]:
    spec = json.loads(environ[DOCKER_SPEC_ENV])
    executable = environ.get("TRACKER_SESSION_EXECUTABLE", _CLI_COMMAND)
    if executable not in {"claude", "codex"}:
        raise ValueError("Неизвестный исполнитель сессии Tracker")
    instance = environ.get("TRACKER_SESSION_INSTANCE_ID", uuid.uuid4().hex[:_INSTANCE_ID_LENGTH])
    if len(instance) != _INSTANCE_ID_LENGTH or any(
        char not in "0123456789abcdef" for char in instance
    ):
        raise ValueError("Некорректный экземпляр контейнера сессии")
    command = [
        "docker",
        "run",
        "-i",
        "--rm",
        "--name",
        f"{spec['name_prefix']}{instance}",
        *spec["docker_args"],
    ]
    if executable == "codex":
        # Внешняя граница sandbox: агент пишет только в явно подключённые
        # каталоги задачи и /tmp; rootfs и обязательные hooks неизменяемы.
        command.append("--read-only")
    for name in forwarded_env_names(environ):
        command += ["-e", name]
    # Только подключение автора задачи; глобальные TWG_* воркера не наследуются.
    if spec.get("twg_authenticated"):
        for name in ("TWG_USER", "TWG_SITE", "TWG_TOKEN"):
            if name in environ:
                command += ["-e", name]
    return [*command, spec["image"], executable, *argv]


def main() -> NoReturn:
    if DOCKER_SPEC_ENV not in os.environ:
        print(
            f"{DOCKER_SPEC_ENV} не задана: обёртку запускает воркер сессий трекера",
            file=sys.stderr,
        )
        sys.exit(_USAGE_EXIT_CODE)
    command = build_command(sys.argv[1:], os.environ)
    os.execvp(command[0], command)  # noqa: S606 — замена процесса на `docker run`


if __name__ == "__main__":
    main()
