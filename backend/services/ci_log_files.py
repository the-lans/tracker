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


def redact(text: str, environment: dict[str, str]) -> str:
    for value in secret_values(environment):
        text = text.replace(value, "***")
    return text


class LogWriter:
    """
    Скрывает секреты, включая значения на границах чанков, до записи на диск.
    """

    def __init__(self, task_code: str, run_id: uuid.UUID, environment: dict[str, str]) -> None:
        self.file = open_log(task_code, run_id, write=True)
        self.secrets = secret_values(environment)
        self.pattern = re.compile("|".join(map(re.escape, self.secrets))) if self.secrets else None
        self.hold = max(map(len, self.secrets), default=1) - 1
        self.pending = ""

    def write(self, text: str, *, final: bool = False) -> str:
        self.pending += text
        cut = len(self.pending) if final else max(0, len(self.pending) - self.hold)
        position = 0
        parts: list[str] = []
        if self.pattern:
            for match in self.pattern.finditer(self.pending):
                if match.start() >= cut:
                    break
                parts.extend((self.pending[position : match.start()], "***"))
                position = match.end()
        # Полное совпадение можно обработать за границей cut; сырой остаток <= hold.
        parts.append(self.pending[position:cut])
        consumed = max(position, cut)
        safe = "".join(parts)
        self.pending = self.pending[consumed:]
        self.file.write(safe.encode("utf-8"))
        self.file.flush()
        return safe

    def close(self) -> None:
        try:
            self.write("", final=True)
        finally:
            self.file.close()
