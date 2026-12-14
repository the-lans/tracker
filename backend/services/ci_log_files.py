"""
Полные журналы CI в артефактах задачи с общей политикой хранения.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import uuid
from typing import BinaryIO

from services.task_artifacts import task_artifacts_dir

LOG_DIRECTORY = "test-logs"
LOG_FILE_MODE = 0o600
LOG_DIRECTORY_MODE = 0o700
MIN_SECRET_LENGTH = 4
TRUNCATION_LOOKAHEAD = len("...") - 1


def log_relative(run_id: uuid.UUID) -> str:
    return f"{LOG_DIRECTORY}/{run_id}.log"


def open_log(task_code: str, run_id: uuid.UUID, *, write: bool = False) -> BinaryIO:
    # Не разыменовываем ссылки, которые мог создать агент в артефактах.
    root = os.open(task_artifacts_dir(task_code), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if write:
            try:
                os.mkdir(LOG_DIRECTORY, mode=LOG_DIRECTORY_MODE, dir_fd=root)
            except FileExistsError:
                pass
        folder = os.open(LOG_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            flags = (
                os.O_NOFOLLOW
                | os.O_NONBLOCK
                | (os.O_WRONLY | os.O_CREAT | os.O_APPEND if write else os.O_RDONLY)
            )
            fd = os.open(f"{run_id}.log", flags, LOG_FILE_MODE, dir_fd=folder)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError(errno.EINVAL, "Журнал должен быть обычным файлом")
                return os.fdopen(fd, "ab" if write else "rb")
            except BaseException:
                os.close(fd)
                raise
        finally:
            os.close(folder)
    finally:
        os.close(root)


def secret_values(environment: dict[str, str]) -> list[str]:
    values = {value for value in environment.values() if len(value) >= MIN_SECRET_LENGTH}
    # pytest-диагностика сериализуется JSON; скрываем также экранированные значения.
    values.update(
        json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        for value in tuple(values)
        for ascii_only in (True, False)
    )
    return sorted(values, key=len, reverse=True)


def truncated_secret_spans(text: str, secrets: list[str]) -> list[tuple[int, int]]:
    """
    Находит префиксы секретов, сокращённые pytest перед многоточием.
    """
    replacements: list[tuple[int, int]] = []
    covered_until = 0
    for marker in re.finditer(r"\.\.\.|…", text):
        end = marker.start()
        for secret in secrets:
            if len(secret) <= MIN_SECRET_LENGTH:
                continue
            start = text.find(
                secret[:MIN_SECRET_LENGTH], max(covered_until, end - len(secret) + 1), end
            )
            while start != -1:
                prefix = text[start:end]
                if len(prefix) >= MIN_SECRET_LENGTH and secret.startswith(prefix):
                    replacements.append((start, end))
                    covered_until = marker.end()
                    break
                start = text.find(secret[:MIN_SECRET_LENGTH], start + 1, end)
            if start != -1:
                break
    return replacements


def redact_truncated(text: str, secrets: list[str]) -> str:
    for start, end in reversed(truncated_secret_spans(text, secrets)):
        text = text[:start] + "***" + text[end:]
    return text


def redact(text: str, environment: dict[str, str]) -> str:
    secrets = secret_values(environment)
    for value in secrets:
        text = text.replace(value, "***")
    return redact_truncated(text, secrets)


class LogWriter:
    """
    Скрывает секреты, включая значения на границах чанков, до записи на диск.
    """

    def __init__(self, task_code: str, run_id: uuid.UUID, environment: dict[str, str]) -> None:
        self.file = open_log(task_code, run_id, write=True)
        self.secrets = secret_values(environment)
        self.pattern = re.compile("|".join(map(re.escape, self.secrets))) if self.secrets else None
        # Держим также три символа многоточия, чтобы не выпустить усечённый секрет.
        self.hold = max(map(len, self.secrets)) + TRUNCATION_LOOKAHEAD if self.secrets else 0
        self.pending = ""

    def write(self, text: str, *, final: bool = False) -> str:
        self.pending += text
        cut = len(self.pending) if final else max(0, len(self.pending) - self.hold)
        spans = (
            [(match.start(), match.end()) for match in self.pattern.finditer(self.pending)]
            if self.pattern
            else []
        )
        spans.extend(truncated_secret_spans(self.pending, self.secrets))
        # Не меняем удерживаемый сырой хвост: короткий секрет может быть началом длинного.
        position = 0
        parts: list[str] = []
        for start, end in sorted(spans):
            if start >= cut:
                break
            if end <= position:
                continue
            if start >= position:
                parts.extend((self.pending[position:start], "***"))
            position = end
        parts.append(self.pending[position:cut])
        safe = "".join(parts)
        self.pending = self.pending[max(position, cut) :]
        self.file.write(safe.encode("utf-8"))
        self.file.flush()
        return safe

    def close(self) -> None:
        try:
            self.write("", final=True)
        finally:
            self.file.close()
