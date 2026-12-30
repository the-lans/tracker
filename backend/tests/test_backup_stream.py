"""
Целостность потока, отсутствие распаковки томов при проверке, сбои и отмена.
"""

import asyncio
import io
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO

import pytest

from services.backup import stream_format
from services.backup.crypto_gpg import GpgError, decrypt_stream, encrypt_stream
from services.backup.storage import StreamInterrupted
from services.backup.stream_format import FormatError, scan_archive
from tests.backup_stream_support import write_fixture


async def chunks(path: Path, *, broken: bool = False) -> AsyncIterator[bytes]:
    data = path.read_bytes()
    yield data[:512]
    if broken:
        raise StreamInterrupted("network interrupted")
    for offset in range(512, len(data), 8192):
        yield data[offset : offset + 8192]


async def encrypted(tmp_path: Path, *, bad_checksum: bool = False) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.bin").write_bytes(b"abc" * 4000)
    (source / "alias").symlink_to("data.bin")
    os.link(source / "data.bin", source / "hardlink")
    target = tmp_path / "copy.gpg"
    event = threading.Event()
    await encrypt_stream(
        lambda output: write_fixture(output, source, bad_checksum=bad_checksum, cancelled=event),
        target,
        passphrase="test",
        cancelled=event,
    )
    return target


class TestStreamBackup:
    def test_large_index(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        source = tmp_path / "source"
        source.mkdir()
        for number in range(40):
            (source / f"file-{number}").write_text("content")
        archive = io.BytesIO()
        write_fixture(archive, source)
        monkeypatch.setattr(stream_format, "MAX_CONTROL_BYTES", 1024)
        result = scan_archive(io.BytesIO(archive.getvalue()), tmp_path / "out")
        assert result["components"][0]["files"] == 40
        index = Path(result["directory"]) / stream_format.STREAM_CHECKSUMS
        assert index.stat().st_size > stream_format.MAX_CONTROL_BYTES

    def test_long_checksum_line(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        source = tmp_path / "source"
        source.mkdir()
        (source / "file").write_text("content")
        archive = io.BytesIO()
        write_fixture(archive, source)
        monkeypatch.setattr(stream_format, "MAX_CHECKSUM_LINE_BYTES", 32)
        with pytest.raises(FormatError, match="Слишком длинная строка"):
            scan_archive(io.BytesIO(archive.getvalue()), tmp_path / "out")

    async def test_scan_and_real_contents(self, tmp_path: Path) -> None:
        target = await encrypted(tmp_path)
        destination = tmp_path / "metadata"
        result = await decrypt_stream(
            chunks(target), lambda source: scan_archive(source, destination), passphrase="test"
        )
        assert result["components"][0]["files"] == 1
        assert not list(destination.rglob("data.bin"))
        assert not list(destination.rglob("*.tar.gz"))
        assert not list(destination.rglob("*.sqlite"))
        restored = tmp_path / "restored"
        await decrypt_stream(
            chunks(target),
            lambda source: scan_archive(
                source, tmp_path / "second", targets={"task_repos": restored}, keep_database=False
            ),
            passphrase="test",
        )
        assert (restored / "data.bin").read_bytes() == b"abc" * 4000
        assert (restored / "alias").is_symlink()
        assert (restored / "hardlink").stat().st_ino == (restored / "data.bin").stat().st_ino
        assert not list((tmp_path / "second").rglob("*.sql.gz"))

    async def test_checksum_error(self, tmp_path: Path) -> None:
        target = await encrypted(tmp_path, bad_checksum=True)
        with pytest.raises(FormatError, match="контрольные суммы"):
            await decrypt_stream(
                chunks(target),
                lambda source: scan_archive(source, tmp_path / "out"),
                passphrase="test",
            )

    async def test_wrong_password_and_truncated_cipher(self, tmp_path: Path) -> None:
        target = await encrypted(tmp_path)
        with pytest.raises((GpgError, FormatError)):
            await decrypt_stream(
                chunks(target),
                lambda source: scan_archive(source, tmp_path / "wrong"),
                passphrase="wrong",
            )
        target.write_bytes(target.read_bytes()[:-20])
        with pytest.raises((GpgError, FormatError)):
            await decrypt_stream(
                chunks(target),
                lambda source: scan_archive(source, tmp_path / "short"),
                passphrase="test",
            )

    async def test_network_failure_is_not_lost(self, tmp_path: Path) -> None:
        target = await encrypted(tmp_path)
        with pytest.raises(StreamInterrupted):
            await decrypt_stream(
                chunks(target, broken=True),
                lambda source: scan_archive(source, tmp_path / "out"),
                passphrase="test",
            )

    async def test_disk_reserve_removes_partial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "source"
        source.mkdir()
        (source / "data").write_bytes(b"test")
        monkeypatch.setattr("shutil.disk_usage", lambda path: SimpleNamespace(free=0))
        target = tmp_path / "copy.partial"
        event = threading.Event()
        with pytest.raises(OSError, match="резерв диска"):
            await encrypt_stream(
                lambda output: write_fixture(output, source, cancelled=event),
                target,
                passphrase="test",
                cancelled=event,
                reserve_bytes=1,
            )
        assert not target.exists() and event.is_set()

    async def test_cancelled_write(self, tmp_path: Path) -> None:
        cancelled, started, stopped = threading.Event(), threading.Event(), threading.Event()

        def produce(output: BinaryIO) -> None:
            started.set()
            try:
                while not cancelled.is_set():
                    output.write(os.urandom(8192))
            finally:
                stopped.set()

        target = tmp_path / "cancel.partial"
        operation = asyncio.create_task(
            encrypt_stream(produce, target, passphrase="test", cancelled=cancelled)
        )
        assert await asyncio.to_thread(started.wait, 5)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert stopped.is_set() and cancelled.is_set()
        assert not target.exists()

    def test_plaintext_truncation(self, tmp_path: Path) -> None:
        source = tmp_path / "source"
        source.mkdir()
        (source / "data").write_bytes(b"content")
        stream = io.BytesIO()
        write_fixture(stream, source)
        with pytest.raises(FormatError):
            scan_archive(io.BytesIO(stream.getvalue()[:-15]), tmp_path / "out")

    async def test_existing_file_is_not_deleted(self, tmp_path: Path) -> None:
        target = tmp_path / "existing.partial"
        target.write_bytes(b"old data")
        event = threading.Event()
        with pytest.raises(FileExistsError):
            await encrypt_stream(
                lambda output: output.write(b"new"), target, passphrase="test", cancelled=event
            )
        assert target.read_bytes() == b"old data"
