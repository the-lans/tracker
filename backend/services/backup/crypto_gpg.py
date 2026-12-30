"""
Шифрование копии паролем администратора (раздел 20.4 ТЗ): каталог копии
`tar` → `gpg --symmetric` AES-256 одним конвейером, без открытого
промежуточного архива. Расшифровать можно на любой машине с gpg — пароль
спросит сам gpg (`restore.sh`).

Пароль передаётся gpg через отдельный канал (`--passphrase-fd`), а не в
аргументах — в списке процессов его не видно.
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import tempfile
import threading
from collections.abc import AsyncIterable, AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO

from app_logging.config import get_logger

logger = get_logger("backup_gpg")

CIPHER_ALGORITHM = "AES256"
STREAM_CHUNK_BYTES = 1024 * 1024
ERROR_TAIL_CHARS = 2000
_GPG_BASE_ARGS = ("gpg", "--batch", "--yes", "--quiet", "--pinentry-mode", "loopback")


class GpgError(Exception):
    """gpg или tar завершились с ошибкой; текст без пароля."""


def _passphrase_pipe(passphrase: str) -> int:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, passphrase.encode() + b"\n")
    finally:
        os.close(write_fd)
    return read_fd


def _gpg_passphrase_args(fd: int) -> list[str]:
    return [*_GPG_BASE_ARGS, "--passphrase-fd", str(fd)]


@asynccontextmanager
async def _gnupg_home() -> AsyncIterator[str]:
    """
    Отдельный GNUPGHOME на запуск: ключей gpg для симметричного шифрования не
    нужно. Каталог — в коротком системном пути: сокет gpg-agent не создаётся
    при длинном. Агент останавливается сразу, а не по таймауту.
    """
    with tempfile.TemporaryDirectory(prefix="gpg-") as home:
        os.chmod(home, 0o700)
        try:
            yield home
        finally:
            process = await asyncio.create_subprocess_exec(
                "gpgconf",
                "--kill",
                "gpg-agent",
                env={**os.environ, "GNUPGHOME": home},
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await process.wait()


async def encrypt_directory(directory: Path, target: Path, *, passphrase: str) -> None:
    """`tar -cf - <каталог>` → `gpg --symmetric` → `target`."""
    async with _gnupg_home() as gnupg_home:
        tar_code, gpg_code, gpg_err = await _encrypt(
            directory,
            target,
            passphrase=passphrase,
            gnupg_home=gnupg_home,
        )
    if tar_code != 0 or gpg_code != 0:
        target.unlink(missing_ok=True)
        raise GpgError(f"Не удалось зашифровать копию (tar {tar_code}, gpg {gpg_code}): {gpg_err}")


async def _encrypt(
    directory: Path,
    target: Path,
    *,
    passphrase: str,
    gnupg_home: str,
) -> tuple[int, int, str]:
    passphrase_fd = _passphrase_pipe(passphrase)
    read_fd, write_fd = os.pipe()
    env = {**os.environ, "GNUPGHOME": gnupg_home}
    try:
        tar_process = await asyncio.create_subprocess_exec(
            "tar",
            "-cf",
            "-",
            "-C",
            str(directory.parent),
            directory.name,
            stdout=write_fd,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "COPYFILE_DISABLE": "1"},
        )
        gpg_process = await asyncio.create_subprocess_exec(
            *_gpg_passphrase_args(passphrase_fd),
            "--symmetric",
            "--cipher-algo",
            CIPHER_ALGORITHM,
            # Архивы внутри уже сжаты gzip.
            "--compress-algo",
            "none",
            "--output",
            str(target),
            stdin=read_fd,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=(passphrase_fd,),
            env=env,
        )
    finally:
        for fd in (passphrase_fd, read_fd, write_fd):
            os.close(fd)
    (_, _), (_, gpg_err) = await asyncio.gather(
        tar_process.communicate(),
        gpg_process.communicate(),
    )
    return tar_process.returncode or 0, gpg_process.returncode or 0, gpg_err.decode().strip()


async def decrypt_to_directory(source: Path, destination: Path, *, passphrase: str) -> None:
    """`gpg --decrypt source` → `tar -xf - -C destination`."""
    destination.mkdir(parents=True, exist_ok=True)
    async with _gnupg_home() as gnupg_home:
        passphrase_fd = _passphrase_pipe(passphrase)
        read_fd, write_fd = os.pipe()
        env = {**os.environ, "GNUPGHOME": gnupg_home}
        try:
            gpg_process = await asyncio.create_subprocess_exec(
                *_gpg_passphrase_args(passphrase_fd),
                "--decrypt",
                str(source),
                stdout=write_fd,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(passphrase_fd,),
                env=env,
            )
            tar_process = await asyncio.create_subprocess_exec(
                "tar",
                "-xf",
                "-",
                "-C",
                str(destination),
                stdin=read_fd,
                stderr=asyncio.subprocess.PIPE,
            )
        finally:
            for fd in (passphrase_fd, read_fd, write_fd):
                os.close(fd)
        (_, gpg_err), (_, tar_err) = await asyncio.gather(
            gpg_process.communicate(),
            tar_process.communicate(),
        )
    if gpg_process.returncode != 0:
        raise GpgError(
            "Не удалось расшифровать копию: неверный пароль или повреждённый архив "
            f"({gpg_err.decode(errors='replace').strip()})",
        )
    if tar_process.returncode != 0:
        raise GpgError(f"Не удалось распаковать копию: {tar_err.decode(errors='replace').strip()}")


async def encrypt_stream[StreamResult](
    writer: Callable[[BinaryIO], StreamResult],
    target: Path,
    *,
    passphrase: str,
    cancelled: threading.Event,
    reserve_bytes: int = 0,
) -> StreamResult:
    """
    Потоковый TAR/gzip → GPG → единственный файл, с ограниченными буферами.
    """
    async with _gnupg_home() as home:
        secret_fd = _passphrase_pipe(passphrase)
        incoming, outgoing = os.pipe()
        try:
            process = await asyncio.create_subprocess_exec(
                *_gpg_passphrase_args(secret_fd),
                "--symmetric",
                "--cipher-algo",
                CIPHER_ALGORITHM,
                "--compress-algo",
                "none",
                stdin=incoming,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(secret_fd,),
                env={**os.environ, "GNUPGHOME": home},
            )
        except BaseException:
            os.close(outgoing)
            raise
        finally:
            os.close(secret_fd)
            os.close(incoming)
        assert process.stdout is not None and process.stderr is not None
        error_task = asyncio.create_task(process.stderr.read())

        def produce() -> StreamResult:
            with os.fdopen(outgoing, "wb") as stream:
                return writer(stream)

        worker = asyncio.create_task(asyncio.to_thread(produce))
        created = False
        try:
            with target.open("xb") as output:
                created = True
                while chunk := await process.stdout.read(STREAM_CHUNK_BYTES):

                    def save() -> None:
                        if shutil.disk_usage(target.parent).free < reserve_bytes + len(chunk):
                            raise OSError(
                                errno.ENOSPC, "Недостаточно места для копии: достигнут резерв диска"
                            )
                        output.write(chunk)

                    await asyncio.to_thread(save)
            result = await asyncio.shield(worker)
            await process.wait()
            error = await error_task
            if process.returncode:
                raise GpgError(
                    "Ошибка потокового шифрования: "
                    + error.decode(errors="replace")[-ERROR_TAIL_CHARS:]
                )
            return result
        except BaseException:
            cancelled.set()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            await asyncio.gather(worker, error_task, return_exceptions=True)
            if created:
                target.unlink(missing_ok=True)
            raise


async def decrypt_stream[StreamResult](
    source: AsyncIterable[bytes], reader: Callable[[BinaryIO], StreamResult], *, passphrase: str
) -> StreamResult:
    """
    Поток S3 → GPG → синхронный TAR-читатель; успех только после EOF и проверки GPG.
    """
    async with _gnupg_home() as home:
        secret_fd = _passphrase_pipe(passphrase)
        incoming, outgoing = os.pipe()
        try:
            process = await asyncio.create_subprocess_exec(
                *_gpg_passphrase_args(secret_fd),
                "--decrypt",
                stdin=asyncio.subprocess.PIPE,
                stdout=outgoing,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(secret_fd,),
                env={**os.environ, "GNUPGHOME": home},
            )
        except BaseException:
            os.close(incoming)
            raise
        finally:
            os.close(secret_fd)
            os.close(outgoing)
        assert process.stdin is not None and process.stderr is not None
        stdin = process.stdin

        async def feed() -> None:
            try:
                async for chunk in source:
                    stdin.write(chunk)
                    await stdin.drain()
            finally:
                stdin.close()

        def consume() -> StreamResult:
            with os.fdopen(incoming, "rb") as stream:
                return reader(stream)

        feeding = asyncio.create_task(feed())
        worker = asyncio.create_task(asyncio.to_thread(consume))
        errors = asyncio.create_task(process.stderr.read())
        try:
            result = await asyncio.shield(worker)
            await feeding
            await process.wait()
            error = await errors
            if process.returncode:
                raise GpgError(
                    "Не удалось расшифровать копию: "
                    + error.decode(errors="replace")[-ERROR_TAIL_CHARS:]
                )
            return result
        except BaseException as original:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            if not feeding.done():
                feeding.cancel()
            await process.wait()
            await asyncio.gather(feeding, worker, errors, return_exceptions=True)
            if isinstance(original, asyncio.CancelledError):
                raise
            feed_error = feeding.exception() if not feeding.cancelled() else None
            if feed_error is not None and not isinstance(
                feed_error, (BrokenPipeError, ConnectionResetError)
            ):
                raise feed_error from original
            error = errors.result()
            if process.returncode and process.returncode > 0 and b"Broken pipe" not in error:
                raise GpgError(
                    "Не удалось расшифровать копию: неверный пароль или "
                    "повреждённый архив ("
                    + error.decode(errors="replace")[-ERROR_TAIL_CHARS:]
                    + ")"
                ) from original
            raise
