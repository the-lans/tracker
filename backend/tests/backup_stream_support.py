"""
Самодостаточный архив для проверки конвейера и квоты staging.
"""

import gzip
import hashlib
import io
import json
import tarfile
import threading
from pathlib import Path
from typing import Any, BinaryIO

from services.backup.archive import ArchiveOptions, archive_into

BUNDLE = "tracker-backup-20261230T000000Z"


def write_fixture(
    output: BinaryIO,
    source: Path,
    *,
    bad_checksum: bool = False,
    cancelled: threading.Event | None = None,
    spool_dir: Path | None = None,
) -> dict[str, Any]:
    records: list[dict[str, str]] = []
    with tarfile.open(fileobj=output, mode="w|gz", compresslevel=6) as archive:

        def record(name: str, digest: str) -> None:
            records.append({"name": name.removeprefix(BUNDLE + "/"), "sha256": digest})

        def add(name: str, data: bytes) -> None:
            member = tarfile.TarInfo(BUNDLE + "/" + name)
            member.size, member.mode = len(data), 0o600
            archive.addfile(member, io.BytesIO(data))
            record(member.name, hashlib.sha256(data).hexdigest())

        stats = archive_into(
            tar=archive,
            root=source,
            component="task_repos",
            options=ArchiveOptions(cancelled=cancelled, spool_dir=spool_dir),
            prefix=BUNDLE + "/volumes/task_repos",
            record=record,
        )
        dump = gzip.compress(b"SELECT 1;\n")
        add("database.sql.gz", dump)
        for name in (".env", "restore.sh", "RESTORE.md", "after-restore.sql"):
            add(name, b"fixture")
        manifest = {
            "format_version": 2,
            "created_at": "2026-12-30T00:00:00Z",
            "tracker_commit": "unknown",
            "database": {
                "name": "tracker",
                "user": "tracker",
                "file": "database.sql.gz",
                "size": len(dump),
                "sha256": hashlib.sha256(dump).hexdigest(),
                "table_counts": {},
            },
            "components": [
                {
                    "name": "task_repos",
                    "present": True,
                    "files": stats.files,
                    "bytes": stats.bytes,
                    "prefix": "volumes/task_repos",
                }
            ],
        }
        add("manifest.json", json.dumps(manifest).encode())
        if bad_checksum:
            records[0]["sha256"] = "0" * 64
        payload = "".join(json.dumps(item) + "\n" for item in records).encode()
        member = tarfile.TarInfo(BUNDLE + "/checksums.jsonl")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    return manifest
