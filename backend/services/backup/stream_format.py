"""
Потоковый читатель v1/v2. Stdlib-only: тот же код встроен в restore.sh.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
from pathlib import Path, PurePosixPath
from typing import IO, Any, BinaryIO, cast

CHUNK_BYTES = 1024 * 1024
STREAM_CHECKSUMS = "checksums.jsonl"
CHECKSUM_FILES = {"SHA256SUMS", STREAM_CHECKSUMS}
MAX_CHECKSUM_LINE_BYTES = 64 * 1024
CONTROL_FILES = {
    ".env",
    "manifest.json",
    "SHA256SUMS",
    STREAM_CHECKSUMS,
    "after-restore.sql",
    "restore.sh",
    "RESTORE.md",
}
MAX_CONTROL_BYTES = 32 * 1024 * 1024
LEGACY_FORMAT_VERSION = 1
STREAM_FORMAT_VERSION = 2
PRIVATE_FILE_MODE = 0o600
PRESERVED_MODE_MASK = 0o777
SQLITE_CACHE_KIB = 2048


class FormatError(Exception):
    pass


class HashReader:
    def __init__(self, source: IO[bytes]) -> None:
        self.source = source
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        data = self.source.read(size)
        self.digest.update(data)
        self.size += len(data)
        return data


def clean_name(name: str) -> str:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\0" in name:
        raise FormatError(f"Недопустимый путь архива: {name!r}")
    return path.as_posix()


def copy_chunks(source: Any, target: Any = None, *, reserve_bytes: int = 0) -> None:
    while chunk := source.read(CHUNK_BYTES):
        if target is not None:
            if reserve_bytes and shutil.disk_usage(
                Path(target.name).parent
            ).free < reserve_bytes + len(chunk):
                raise FormatError("Недостаточно места для проверки копии: достигнут резерв диска")
            target.write(chunk)


def safe_filter(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    # Создать внешнюю символическую ссылку безопасно; разыменовывать её при записи — нет.
    safe = tarfile.data_filter(
        member.replace(linkname=".") if member.issym() else member, destination
    )
    if member.issym():
        safe = safe.replace(linkname=member.linkname)
    # Проверка путей/ссылок — data_filter, владельцы и режим — из исходного тома.
    return safe.replace(
        uid=member.uid,
        gid=member.gid,
        uname=member.uname,
        gname=member.gname,
        mode=member.mode & PRESERVED_MODE_MASK,
    )


DirectoryAttrs = tuple[Path, int, int, int, float]


def extract_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    target: Path,
    directories: list[DirectoryAttrs],
) -> None:
    if member.isdir():
        safe_filter(member, str(target))
        archive.extract(member, target, set_attrs=False, numeric_owner=True, filter=safe_filter)
        directories.append(
            (target / member.name, member.mode, member.uid, member.gid, member.mtime)
        )
    else:
        archive.extract(member, target, numeric_owner=True, filter=safe_filter)


def finish_directories(directories: list[DirectoryAttrs]) -> None:
    for path, mode, uid, gid, modified in reversed(directories):
        if path.is_symlink():
            raise FormatError("Каталог подменён ссылкой при восстановлении")
        os.chmod(path, mode & PRESERVED_MODE_MASK)
        if os.geteuid() == 0:
            os.chown(path, uid, gid)
        os.utime(path, (modified, modified))


def drain_padding(source: Any) -> None:
    while chunk := source.read(CHUNK_BYTES):
        if chunk.strip(b"\0"):
            raise FormatError("Неизвестные данные после конца TAR")


def nested_archive(source: Any, target: Path | None) -> int:
    files = 0
    directories: list[DirectoryAttrs] = []
    with gzip.GzipFile(fileobj=source) as decoded:
        with tarfile.open(fileobj=decoded, mode="r|") as archive:
            for member in archive:
                clean_name(member.name)
                if member.isfile():
                    files += 1
                if target is not None:
                    extract_member(archive, member, target, directories)
                elif member.isfile():
                    content = archive.extractfile(member)
                    if content is not None:
                        copy_chunks(content)
                archive.members.clear()  # type: ignore[attr-defined]
            drain_padding(archive.fileobj)
            copy_chunks(decoded)  # CRC gzip, включая хвост после end-of-tar.
    copy_chunks(source)
    finish_directories(directories)
    return files


def _verify_checksums(index: sqlite3.Connection, checksums: Path) -> int:
    checked = 0
    with checksums.open("rb") as lines:
        while raw_line := lines.readline(MAX_CHECKSUM_LINE_BYTES + 1):
            if len(raw_line) > MAX_CHECKSUM_LINE_BYTES:
                raise FormatError("Слишком длинная строка контрольных сумм")
            line = raw_line.decode()
            if not line.strip():
                continue
            if checksums.name == STREAM_CHECKSUMS:
                record = json.loads(line)
                name, digest = record["name"], record["sha256"]
            else:
                digest, name = line.rstrip("\n").split("  ", 1)
            name = clean_name(name)
            row = index.execute(
                "SELECT digest,checked FROM members WHERE name=?", (name,)
            ).fetchone()
            if row is None or row[0] != digest or row[1]:
                raise FormatError(f"Не сошлись контрольные суммы: {name}")
            index.execute("UPDATE members SET checked=1 WHERE name=?", (name,))
            checked += 1
    unchecked = index.execute(
        "SELECT name FROM members WHERE digest IS NOT NULL AND checked=0 AND name!=? LIMIT 1",
        (checksums.name,),
    ).fetchone()
    if unchecked:
        raise FormatError(f"Нет контрольной суммы: {unchecked[0]}")
    return checked


def _validate_manifest(
    *,
    index: sqlite3.Connection,
    manifest: dict[str, Any],
    compressed: bool,
    counts: dict[str, int],
    present_components: set[str],
    component_bytes: dict[str, int],
) -> list[dict[str, Any]]:
    version = manifest.get("format_version", LEGACY_FORMAT_VERSION)
    if (
        version not in (LEGACY_FORMAT_VERSION, STREAM_FORMAT_VERSION)
        or (version == STREAM_FORMAT_VERSION) != compressed
    ):
        raise FormatError("Неподдерживаемый формат копии")
    database = manifest["database"]
    sql_name = clean_name(database["file"])
    if "/" in sql_name or not sql_name.endswith(".sql.gz"):
        raise FormatError("Некорректный путь дампа БД")
    row = index.execute("SELECT digest,size FROM members WHERE name=?", (sql_name,)).fetchone()
    if row != (database["sha256"], database["size"]):
        raise FormatError("Дамп не совпадает с manifest")
    components = []
    declared = [entry["name"] for entry in manifest["components"] if entry["present"]]
    if set(declared) != present_components or len(set(declared)) != len(declared):
        raise FormatError("Состав томов не совпадает с manifest")
    for component in manifest["components"]:
        name = component["name"]
        if not isinstance(name, str) or not name or not all(c.isalnum() or c == "_" for c in name):
            raise FormatError("Некорректное имя компонента")
        if component["present"]:
            if version == LEGACY_FORMAT_VERSION:
                file = component["file"]
                if file != name + ".tar.gz":
                    raise FormatError("Некорректный путь компонента")
                entry = index.execute(
                    "SELECT digest,size FROM members WHERE name=?", (file,)
                ).fetchone()
                if entry != (component["sha256"], component["size"]):
                    raise FormatError(f"Архив {file} не совпадает с manifest")
            elif component.get("prefix") != "volumes/" + name:
                raise FormatError("Некорректный префикс компонента")
            if counts.get(name, 0) != component["files"]:
                raise FormatError(f"Число файлов {name} не совпадает с manifest")
            if (
                version == STREAM_FORMAT_VERSION
                and component_bytes.get(name, 0) != component["bytes"]
            ):
                raise FormatError(f"Размер {name} не совпадает с manifest")
            components.append({"name": name, "files": component["files"]})
    if set(counts) != {c["name"] for c in manifest["components"] if c["present"] and c["files"]}:
        # Пустые тома допустимы; неизвестные компоненты — нет.
        if set(counts) - {c["name"] for c in manifest["components"] if c["present"]}:
            raise FormatError("Неизвестный компонент в копии")
    return components


def scan_archive(
    source: BinaryIO,
    destination: Path,
    *,
    targets: dict[str, Path] | None = None,
    keep_database: bool = True,
    reserve_bytes: int = 0,
) -> dict[str, Any]:
    """
    Проверяет все байты; на диск пишет только метаданные/дамп, либо целевые тома.
    """
    destination.mkdir(parents=True, exist_ok=True)
    for target in (targets or {}).values():
        if target.is_symlink():
            raise FormatError("Целевой каталог — символическая ссылка")
        target.mkdir(parents=True, exist_ok=True)
    index_path = destination / ".stream-index.sqlite"
    index_fd = os.open(index_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
    os.close(index_fd)
    index = sqlite3.connect(index_path)
    index.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_KIB}")
    index.execute(
        "CREATE TABLE members (name TEXT PRIMARY KEY, digest TEXT, size INTEGER, "
        "checked INTEGER DEFAULT 0)"
    )
    directories: list[DirectoryAttrs] = []
    counts: dict[str, int] = {}
    present_components: set[str] = set()
    component_bytes: dict[str, int] = {}
    bundle: str | None = None
    checksums: Path | None = None
    directory: Path | None = None
    try:
        buffered = (
            io.BufferedReader(cast(Any, source))
            if not isinstance(source, io.BufferedReader)
            else source
        )
        compressed = buffered.peek(2).startswith(b"\x1f\x8b")
        decoded: Any = gzip.GzipFile(fileobj=buffered) if compressed else buffered
        with tarfile.open(fileobj=decoded, mode="r|") as archive:
            for member in archive:
                name = clean_name(member.name)
                parts = PurePosixPath(name).parts
                if not parts or not parts[0].startswith("tracker-backup-"):
                    raise FormatError("В копии нет единственного каталога tracker-backup-*")
                if bundle is None:
                    bundle = parts[0]
                    directory = destination / bundle
                    directory.mkdir()
                if parts[0] != bundle:
                    raise FormatError("Несколько корневых каталогов в копии")
                relative = PurePosixPath(*parts[1:]).as_posix()
                index.execute("INSERT INTO members(name) VALUES (?)", (relative,))
                component = parts[2] if len(parts) >= 3 and parts[1] == "volumes" else None
                if component is not None:
                    present_components.add(component)
                if member.issym() or member.islnk():
                    # Ссылки не читаются как файлы и не разыменовываются проверкой.
                    if member.islnk():
                        clean_name(member.linkname)
                if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                    raise FormatError(f"Недопустимый тип записи {name}")
                if member.isfile():
                    content = archive.extractfile(member)
                    if content is None:
                        raise FormatError(f"Не читается {name}")
                    reader = HashReader(content)
                    if component is not None:
                        counts[component] = counts.get(component, 0) + 1
                        component_bytes[component] = component_bytes.get(component, 0) + member.size
                        if targets is not None and component in targets:
                            rewritten = member.replace(name=PurePosixPath(*parts[3:]).as_posix())
                            # extractfile повторно не используется: читаем через тот же hash-reader.
                            target = targets[component] / rewritten.name
                            tarfile.data_filter(rewritten, str(targets[component]))
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with target.open("xb") as output:
                                copy_chunks(reader, output)
                            os.chmod(target, member.mode & PRESERVED_MODE_MASK)
                            os.utime(target, (member.mtime, member.mtime))
                            if os.geteuid() == 0:
                                os.chown(target, member.uid, member.gid)
                        else:
                            copy_chunks(reader)
                    elif len(parts) == 2 and relative.endswith(".tar.gz"):
                        component = relative.removesuffix(".tar.gz")
                        present_components.add(component)
                        try:
                            counts[component] = nested_archive(
                                reader, (targets or {}).get(component)
                            )
                        except (OSError, EOFError, tarfile.TarError) as exc:
                            raise FormatError(
                                f"Архив {relative} не читается: {type(exc).__name__}"
                            ) from exc
                    elif len(parts) == 2 and (
                        relative in CONTROL_FILES or relative.endswith(".sql.gz")
                    ):
                        if (
                            relative not in CHECKSUM_FILES
                            and not relative.endswith(".sql.gz")
                            and member.size > MAX_CONTROL_BYTES
                        ):
                            raise FormatError(f"Слишком большие метаданные: {relative}")
                        assert directory is not None
                        target = directory / relative
                        if relative.endswith(".sql.gz") and not keep_database:
                            copy_chunks(reader)
                        else:
                            with target.open("xb") as output:
                                copy_chunks(reader, output, reserve_bytes=reserve_bytes)
                            target.chmod(PRIVATE_FILE_MODE)
                        if relative in CHECKSUM_FILES:
                            if checksums is not None:
                                raise FormatError("Несколько списков контрольных сумм")
                            checksums = target
                    else:
                        raise FormatError(f"Неизвестный файл формата копии: {relative}")
                    if reader.size != member.size:
                        raise FormatError(f"Размер файла не совпадает: {relative}")
                    index.execute(
                        "UPDATE members SET digest=?,size=? WHERE name=?",
                        (reader.digest.hexdigest(), reader.size, relative),
                    )
                elif component is not None and targets is not None and component in targets:
                    relative_member = PurePosixPath(*parts[3:]).as_posix()
                    if relative_member != "." or member.isdir():
                        rewritten = member.replace(name=relative_member)
                        if member.islnk():
                            link = PurePosixPath(clean_name(member.linkname))
                            prefix = PurePosixPath(bundle, "volumes", component)
                            if not link.is_relative_to(prefix):
                                raise FormatError("Жёсткая ссылка выходит за границы тома")
                            rewritten = rewritten.replace(
                                linkname=link.relative_to(prefix).as_posix()
                            )
                        extract_member(archive, rewritten, targets[component], directories)
                archive.members.clear()  # type: ignore[attr-defined]
            drain_padding(archive.fileobj)
            copy_chunks(decoded)
        if compressed:
            decoded.close()
        if directory is None or checksums is None:
            raise FormatError("В копии нет каталога или контрольных сумм")
        checked = _verify_checksums(index, checksums)
        for required in (".env", "manifest.json", "restore.sh", "RESTORE.md"):
            if not (directory / required).is_file():
                raise FormatError(f"В копии нет {required}")
        manifest = json.loads((directory / "manifest.json").read_text())
        components = _validate_manifest(
            index=index,
            manifest=manifest,
            compressed=compressed,
            counts=counts,
            present_components=present_components,
            component_bytes=component_bytes,
        )
        finish_directories(directories)
        return {
            "directory": str(directory),
            "manifest": manifest,
            "checksums": checked,
            "components": components,
        }
    except (OSError, EOFError, tarfile.TarError, sqlite3.Error, ValueError, KeyError) as exc:
        raise FormatError(f"Копия не читается: {exc}") from exc
    finally:
        index.close()
        index_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    parser.add_argument("--targets", type=Path)
    parser.add_argument("--skip-database", action="store_true")
    parser.add_argument("--clear-targets", action="store_true")
    arguments = parser.parse_args()
    destinations = None
    if arguments.targets:
        destinations = {
            name: Path(path) for name, path in json.loads(arguments.targets.read_text()).items()
        }
    if arguments.clear_targets and destinations:
        for path in destinations.values():
            if path.is_symlink():
                raise FormatError("Целевой каталог — символическая ссылка")
            path.mkdir(parents=True, exist_ok=True)
            for entry in path.iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
    result = scan_archive(
        sys.stdin.buffer,
        arguments.destination,
        targets=destinations,
        keep_database=not arguments.skip_database,
    )
    print(
        json.dumps(
            {key: result[key] for key in ("directory", "checksums", "components")},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
