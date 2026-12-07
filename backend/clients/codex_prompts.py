"""
Инструкции и текстовые команды шаблонов Tracker для Codex.
"""

from __future__ import annotations

import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

import yaml

from clients.agent_types import AgentError, AgentFailure
from services.command_arguments import parse_arguments, prepare_arguments

COMMAND_NAME = re.compile(r"[a-zA-Z0-9_-]+(?::[a-zA-Z0-9_-]+)*")
INSTRUCTION_LIMIT = 120_000
INFORMATIONAL_METADATA = frozenset({"description", "argument-hint", "name", "model"})


def _read(root: Path, relative: Path) -> str:
    if relative.is_absolute() or ".." in relative.parts:
        raise AgentError("Файл инструкций выходит за рабочий каталог")
    try:
        with ExitStack() as stack:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for part in relative.parts[:-1]:
                directory = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                stack.callback(os.close, directory)
            descriptor = os.open(
                relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            stack.callback(os.close, descriptor)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise AgentError("Инструкции должны быть обычным файлом")
            with os.fdopen(os.dup(descriptor), encoding="utf-8") as handle:
                text = handle.read(INSTRUCTION_LIMIT + 1)
    except OSError as exc:
        raise AgentError("Не удалось безопасно прочитать файл инструкций") from exc
    if len(text) > INSTRUCTION_LIMIT:
        raise AgentError("Файл инструкций превышает допустимый размер")
    return text


def workspace_instructions(root: Path) -> str:
    paths = [Path("CLAUDE.md")]
    rules = root / ".claude" / "rules"
    if rules.is_dir() and rules.resolve().is_relative_to(root.resolve()):
        paths.extend(path.relative_to(root) for path in sorted(rules.rglob("*.md")))
    parts = []
    for path in paths:
        if (root / path).is_file():
            parts.append(f"\nИнструкции проекта ({path}):\n{_read(root, path)}")
    text = "\n".join(parts)
    if len(text) > INSTRUCTION_LIMIT:
        raise AgentError("Объём инструкций проекта превышает допустимый размер")
    return text


def expand_command(prompt: str, root: Path) -> str:
    if not prompt.lstrip().startswith("/"):
        return prompt
    name = prompt.lstrip().split(maxsplit=1)[0][1:]
    if not COMMAND_NAME.fullmatch(name):
        raise AgentError(
            "Некорректное имя команды Codex",
            failure=AgentFailure("invalid_request", False, "runtime"),
        )
    relative = Path(".claude/commands") / (name.replace(":", "/") + ".md")
    if not (root / relative).is_file():
        raise AgentError(
            f"Команда /{name} не поддерживается исполнителем Codex; используйте действия Tracker",
            failure=AgentFailure("invalid_request", False, "runtime"),
        )
    text = _read(root, relative)
    if text.startswith("---\n"):
        header, separator, body = text[4:].partition("\n---")
        if not separator:
            raise AgentError("Некорректные метаданные команды")
        try:
            metadata = yaml.safe_load(header) or {}
        except yaml.YAMLError as exc:
            raise AgentError("Некорректные метаданные команды") from exc
        if not isinstance(metadata, dict) or set(metadata) - INFORMATIONAL_METADATA:
            raise AgentError(
                "Настройки исполнения этой команды не поддерживаются Codex",
                failure=AgentFailure("invalid_request", False, "runtime"),
            )
        text = body.lstrip("\n")
    invocation = prompt.lstrip().split(maxsplit=1)
    arguments = parse_arguments(invocation[1] if len(invocation) > 1 else "", name=name)
    prepared = prepare_arguments(text, arguments)
    return prepared.expand(prepared.text)
