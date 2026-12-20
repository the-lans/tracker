"""Консервативная проверка команд чтения для режима планирования."""

from __future__ import annotations

import re
import shlex

_SED_PRINT = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p\Z")
_RG_OPTIONS = frozenset(
    {
        "-n",
        "--line-number",
        "--files",
        "-i",
        "--ignore-case",
        "-l",
        "--files-with-matches",
        "--hidden",
        "--no-ignore",
        "--glob",
        "-g",
        "-e",
        "--regexp",
        "-F",
        "--fixed-strings",
        "--",
        "--max-count",
        "-S",
        "-s",
        "--no-config",
        "-m",
        "-A",
        "-B",
        "-C",
        "--context",
        "--after-context",
        "--before-context",
        "--count",
        "-c",
        "--type",
        "-t",
        "--type-not",
        "--iglob",
        "--max-depth",
        "--files-without-match",
        "--no-heading",
        "--heading",
        "--color",
        "--json",
    }
)

MAX_SHELL_COMMAND_LENGTH = 16 * 1024
MAX_SHELL_SEGMENTS = 64
_SIMPLE_READ_OPTIONS = {
    "cd": frozenset({"--", "-L", "-P"}),
    "nl": frozenset({"--", "-b", "-ba", "-bt", "-n", "-w", "-s", "-v"}),
    "grep": frozenset({"--", "-n", "-r", "-R", "-i", "-E", "-F", "-v", "-l", "-c", "-e"}),
    "cut": frozenset({"--", "-d", "-f", "-c", "-b", "-s"}),
    "sort": frozenset({"--", "-n", "-r", "-u", "-h", "-k", "-t"}),
    "stat": frozenset({"--", "-c", "-f", "-L"}),
    "du": frozenset({"--", "-h", "-s", "-sh", "-a", "-d"}),
    "which": frozenset({"-a", "--"}),
    "pwd": frozenset({"-L", "-P"}),
    "cat": frozenset({"--", "-n", "-b", "-s", "-A", "-E", "-T", "-v"}),
    "head": frozenset({"--", "-n", "-c", "-q", "-v", "--lines", "--bytes"}),
    "tail": frozenset({"--", "-n", "-c", "-q", "-v", "--lines", "--bytes"}),
    "wc": frozenset({"--", "-l", "-w", "-c", "-m", "-L"}),
    "ls": frozenset({"--", "-l", "-a", "-la", "-al", "-lh", "-lah", "-h", "-d", "-R"}),
}
_GIT_PREFIX = ["--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false"]
_GIT_READ_OPTIONS = {
    "status": frozenset(
        {"--short", "-s", "--branch", "-b", "--porcelain", "--porcelain=v1", "--untracked-files=no"}
    ),
    "diff": frozenset(
        {
            "--no-ext-diff",
            "--no-textconv",
            "--stat",
            "--name-only",
            "--name-status",
            "--cached",
            "--staged",
            "--numstat",
            "--",
        }
    ),
    "show": frozenset(
        {"--no-ext-diff", "--no-textconv", "--stat", "--name-only", "--oneline", "--"}
    ),
    "log": frozenset({"--no-ext-diff", "--no-textconv", "--oneline", "--stat", "-n", "--"}),
    "ls-files": frozenset(
        {"--stage", "--others", "--exclude-standard", "--cached", "--deleted", "--modified", "--"}
    ),
    "rev-parse": frozenset(
        {"--show-toplevel", "--show-prefix", "--git-dir", "--abbrev-ref", "--verify", "--"}
    ),
}
_FIND_FILTERS = frozenset({"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth"})


def is_plan_shell_read(command: object) -> bool:
    """
    Проверить ограниченный набор чтений, без вычислений shell и произвольного кода.
    """
    if (
        not isinstance(command, str)
        or len(command) > MAX_SHELL_COMMAND_LENGTH
        or not command.strip()
    ):
        return False
    try:
        if len(command.encode("utf-8")) > MAX_SHELL_COMMAND_LENGTH:
            return False
    except UnicodeEncodeError:
        return False
    if "\x00" in command or "\r" in command:
        return False
    segments = _split_commands(command.strip())
    if segments is None:
        return False
    try:
        return all(_read_command(shlex.split(segment)) for segment in segments)
    except ValueError:
        return False


def _split_commands(command: str) -> list[str] | None:
    """
    Сохранить кавычки при проверке операторов и раскрываемых shell-шаблонов.
    """
    segments: list[str] = []
    start = 0
    index = 0
    quote: str | None = None
    word_started = False
    word_has_slash = False
    while index < len(command):
        char = command[index]
        if quote is not None:
            if char == quote:
                quote = None
            elif quote == '"' and char in "$`\\":
                return None
            elif char == "/":
                word_has_slash = True
        elif char in {"'", '"'}:
            quote = char
            word_started = True
        elif char in ";|\n" or command[index : index + 2] == "&&":
            segment = command[start:index].strip()
            if not segment and char == "\n":
                start = index + 1
                index += 1
                continue
            if not segment or len(segments) >= MAX_SHELL_SEGMENTS - 1:
                return None
            segments.append(segment)
            index += 2 if command[index : index + 2] in {"&&", "||"} else 1
            start = index
            word_started = False
            word_has_slash = False
            continue
        elif char.isspace():
            word_started = False
            word_has_slash = False
        elif char in "&()$`<>{}\\" or (char == "#" and not word_started):
            return None
        elif char in "*?[" and not word_has_slash:
            # Голый glob может раскрыться в опасный флаг вроде --pre.
            return None
        else:
            word_started = True
            word_has_slash = word_has_slash or char == "/"
        index += 1
    last = command[start:].strip()
    if quote is not None or not last:
        return None
    return [*segments, last]


def _read_command(tokens: list[str]) -> bool:
    if not tokens:
        return False
    if tokens[0] in _SIMPLE_READ_OPTIONS:
        return all(
            not token.startswith("-")
            or token in _SIMPLE_READ_OPTIONS[tokens[0]]
            or (tokens[0] in {"head", "tail"} and bool(re.fullmatch(r"-\d+", token)))
            for token in tokens[1:]
        )
    if tokens[0] == "find":
        return _find_read(tokens[1:])
    if tokens[0] == "git":
        return _git_read(tokens[1:])
    if tokens[0] == "sed":
        return (
            len(tokens) >= 3
            and tokens[1] == "-n"
            and all(_SED_PRINT.fullmatch(part.strip()) is not None for part in tokens[2].split(";"))
            and all(not value.startswith("-") for value in tokens[3:])
        )
    if tokens[0] == "rg":
        # Не допускаем --pre: rg умеет запускать внешний обработчик файлов.
        return len(tokens) > 1 and all(
            not token.startswith("-")
            or token in _RG_OPTIONS
            or ("=" in token and token.partition("=")[0] in _RG_OPTIONS)
            for token in tokens[1:]
        )
    if tokens[0] == "command":
        return (
            len(tokens) >= 3
            and tokens[1] == "-v"
            and all(not token.startswith("-") for token in tokens[2:])
        )
    return False


def _find_read(tokens: list[str]) -> bool:
    """
    Только пути, фильтры и печать: без exec/delete/fprint и неизвестных действий.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _FIND_FILTERS:
            index += 2
            if index > len(tokens) or tokens[index - 1].startswith("-"):
                return False
        elif token in {"-print", "-print0"} or not token.startswith("-"):
            index += 1
        else:
            return False
    return True


def _git_read(tokens: list[str]) -> bool:
    """Git без pager, fsmonitor, обновления индекса, внешних diff/textconv."""
    if len(tokens) <= len(_GIT_PREFIX) or tokens[: len(_GIT_PREFIX)] != _GIT_PREFIX:
        return False
    operation, *arguments = tokens[len(_GIT_PREFIX) :]
    options = _GIT_READ_OPTIONS.get(operation)
    if options is None:
        return False
    # После -- аргументы являются путями, а не защитными опциями Git.
    option_arguments = arguments[: arguments.index("--")] if "--" in arguments else arguments
    if operation in {"diff", "show", "log"} and not {"--no-ext-diff", "--no-textconv"}.issubset(
        option_arguments
    ):
        return False
    return all(not arg.startswith("-") or arg in options for arg in option_arguments)
