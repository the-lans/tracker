"""
Закреплённая копия Git-метаданных вне доступного агенту каталога.

Дескрипторы с O_NOFOLLOW исключают подмену путей при копировании. Конфиг,
хуки, alternates и служебные каталоги не переходят в доверенный Git-каталог.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
import tempfile
import threading
import uuid
from pathlib import Path

from services.errors import ConflictError, ValidationError

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_CONFIG_MAX_BYTES = 1024 * 1024
_COPY_CHUNK_BYTES = 256 * 1024
_TEMP_FILE_MODE = 0o600
_PACKED_REFS_LOCK_FILE = "packed-refs.lock"
_NO_DIRECTORY_FD = -1
_METADATA = ("index", "HEAD", "packed-refs", "refs", "objects")
_SHARED_INDEX_PATTERN = r"sharedindex\.(?:[0-9a-f]{40}|[0-9a-f]{64})"


def _read_file(folder: int, name: str) -> bytes:
    fd = os.open(name, _FILE_FLAGS, dir_fd=folder)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValidationError("Git-метаданные должны быть обычными файлами")
        content = source.read(_CONFIG_MAX_BYTES + 1)
        if len(content) > _CONFIG_MAX_BYTES:
            raise ValidationError("Git-конфиг превышает допустимый размер")
        return content


def _copy_tree(
    source: int,
    target: int,
    *,
    objects: bool = False,
    cancelled: threading.Event,
) -> None:
    for name in os.listdir(source):
        if cancelled.is_set():
            raise InterruptedError("Git snapshot cancelled")
        if name.endswith(".lock") or (objects and name == "info"):
            continue
        info = os.stat(name, dir_fd=source, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, _DIRECTORY_FLAGS, dir_fd=source)
            try:
                try:
                    os.mkdir(name, dir_fd=target)
                except FileExistsError:
                    pass
                destination = os.open(name, _DIRECTORY_FLAGS, dir_fd=target)
                try:
                    _copy_tree(child, destination, objects=objects, cancelled=cancelled)
                finally:
                    os.close(destination)
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode):
            _copy_file(source, target, name, skip_existing=objects, cancelled=cancelled)
        else:
            raise ValidationError("Ссылки и специальные файлы в Git-метаданных запрещены")


def _copy_file(
    source: int,
    target: int,
    name: str,
    *,
    skip_existing: bool = False,
    cancelled: threading.Event,
) -> None:
    incoming = os.open(name, _FILE_FLAGS, dir_fd=source)
    with os.fdopen(incoming, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValidationError("Git-метаданные должны быть обычными файлами")
        if skip_existing:
            try:
                info = os.stat(name, dir_fd=target, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise ValidationError("Недопустимый файл Git-объекта")
                return
        temporary = f".tracker-{uuid.uuid4().hex}"
        outgoing = os.open(
            temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, _TEMP_FILE_MODE, dir_fd=target
        )
        try:
            with os.fdopen(outgoing, "wb") as destination:
                while chunk := stream.read(_COPY_CHUNK_BYTES):
                    if cancelled.is_set():
                        raise InterruptedError("Git snapshot cancelled")
                    destination.write(chunk)
            os.replace(temporary, name, src_dir_fd=target, dst_dir_fd=target)
        finally:
            try:
                os.unlink(temporary, dir_fd=target)
            except FileNotFoundError:
                pass


def _remove_packed_refs(folder: int, refs: set[str]) -> None:
    """
    Удаляем только подтверждённо отсутствующие refs, не следуя ссылкам.
    """
    try:
        lock = os.open(
            _PACKED_REFS_LOCK_FILE,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            _TEMP_FILE_MODE,
            dir_fd=folder,
        )
    except FileExistsError as exc:
        raise ConflictError("Git-ссылки изменяются; повторите fetch") from exc
    try:
        with os.fdopen(lock, "wb") as destination:
            try:
                packed = _read_file(folder, "packed-refs")
            except FileNotFoundError:
                return
            skip_peeled = False
            encoded = {ref.encode() for ref in refs}
            for line in packed.splitlines(keepends=True):
                if line.startswith(b"^"):
                    if not skip_peeled:
                        destination.write(line)
                    continue
                skip_peeled = line.rstrip().split(b" ", 1)[-1] in encoded
                if not skip_peeled:
                    destination.write(line)
        os.replace(_PACKED_REFS_LOCK_FILE, "packed-refs", src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        try:
            os.unlink(_PACKED_REFS_LOCK_FILE, dir_fd=folder)
        except FileNotFoundError:
            pass


class GitSnapshot:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.cancelled = threading.Event()
        self.deleted_branches: set[str] = set()
        self._temporary = tempfile.TemporaryDirectory(prefix="tracker-git-operation-")
        self.directory = Path(self._temporary.name)
        self.fd = _NO_DIRECTORY_FD
        self.config_path = self.directory / "source.config"
        try:
            parent = os.open(path.parent, _DIRECTORY_FLAGS)
            try:
                workspace = os.open(path.name, _DIRECTORY_FLAGS, dir_fd=parent)
                try:
                    self.fd = os.open(".git", _DIRECTORY_FLAGS, dir_fd=workspace)
                finally:
                    os.close(workspace)
            finally:
                os.close(parent)
            # Этот файл используется только git config --file --no-includes в пустом cwd.
            self.config_path.write_bytes(_read_file(self.fd, "config"))
            for name in ("commondir", "objects/info/alternates", "objects/info/http-alternates"):
                # Проверка не открывает ссылки; objects/info никогда не копируется.
                try:
                    os.stat(name, dir_fd=self.fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise ValidationError("Внешние Git-хранилища не поддерживаются")
        except BaseException:
            self.close()
            raise

    def capture(self, *, index_only: bool = False) -> None:
        destination = os.open(self.directory, _DIRECTORY_FLAGS)
        try:
            for name in ("index", "HEAD") if index_only else _METADATA:
                try:
                    info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    source = os.open(name, _DIRECTORY_FLAGS, dir_fd=self.fd)
                    try:
                        try:
                            os.mkdir(name, dir_fd=destination)
                        except FileExistsError:
                            pass
                        target = os.open(name, _DIRECTORY_FLAGS, dir_fd=destination)
                        try:
                            _copy_tree(
                                source, target, objects=name == "objects", cancelled=self.cancelled
                            )
                        finally:
                            os.close(target)
                    finally:
                        os.close(source)
                elif stat.S_ISREG(info.st_mode):
                    _copy_file(self.fd, destination, name, cancelled=self.cancelled)
                else:
                    raise ValidationError("Ссылки и специальные файлы в Git-метаданных запрещены")
            # Индекс уже закреплён в копии; новые sharedindex появляются до публикации index.
            for name in os.listdir(self.fd):
                if re.fullmatch(_SHARED_INDEX_PATTERN, name):
                    _copy_file(self.fd, destination, name, cancelled=self.cancelled)
            if index_only:
                self._capture_excludes()
        finally:
            os.close(destination)

    def _capture_excludes(self) -> None:
        try:
            folder = os.open("info", _DIRECTORY_FLAGS, dir_fd=self.fd)
        except FileNotFoundError:
            return
        try:
            try:
                content = _read_file(folder, "exclude")
            except FileNotFoundError:
                return
        finally:
            os.close(folder)
        target = self.directory / "info"
        target.mkdir(exist_ok=True)
        (target / "exclude").write_bytes(content)

    def publish_fetch(self, branches: tuple[str, ...]) -> None:
        # HEAD, index и рабочие файлы не меняются. Записываем только объекты и origin refs.
        current = os.open(self.path / ".git", _DIRECTORY_FLAGS)
        try:
            if not os.path.samestat(os.fstat(current), os.fstat(self.fd)):
                raise ConflictError("Git-каталог изменился во время операции; повторите fetch")
        finally:
            os.close(current)
        source = os.open(self.directory / "objects", _DIRECTORY_FLAGS)
        target = os.open("objects", _DIRECTORY_FLAGS, dir_fd=self.fd)
        try:
            _copy_tree(source, target, objects=True, cancelled=self.cancelled)
        finally:
            os.close(source)
            os.close(target)
        deleted = self.deleted_branches.intersection(branches)
        if deleted:
            _remove_packed_refs(self.fd, {f"refs/remotes/origin/{branch}" for branch in deleted})
        for branch in branches:
            relative = Path("refs/remotes/origin") / branch
            source_path = self.directory / relative
            if not source_path.is_file() and branch not in deleted:
                continue
            folder = os.dup(self.fd)
            try:
                for part in relative.parts[:-1]:
                    try:
                        os.mkdir(part, dir_fd=folder)
                    except FileExistsError:
                        pass
                    child = os.open(part, _DIRECTORY_FLAGS, dir_fd=folder)
                    os.close(folder)
                    folder = child
                if branch in deleted:
                    try:
                        os.unlink(relative.name, dir_fd=folder)
                    except FileNotFoundError:
                        pass
                    continue
                source_folder = os.open(source_path.parent, _DIRECTORY_FLAGS)
                try:
                    _copy_file(source_folder, folder, relative.name, cancelled=self.cancelled)
                finally:
                    os.close(source_folder)
            finally:
                os.close(folder)

    async def copy(self, branches: tuple[str, ...] | None = None) -> None:
        copying = asyncio.create_task(
            asyncio.to_thread(
                self.capture if branches is None else lambda: self.publish_fetch(branches)
            )
        )
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                await asyncio.shield(copying)
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
                self.cancelled.set()
                if copying.cancelled():
                    raise cancellation
            except Exception:
                # Ошибка завершения копии не заменяет исходную отмену.
                if cancellation is not None:
                    raise cancellation from None
                raise
            else:
                if cancellation is not None:
                    raise cancellation
                return

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = _NO_DIRECTORY_FD
        self._temporary.cleanup()
