"""
Полный файловый путь v1: новый restore.sh → совместимый installer → тома.
"""

import asyncio
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path
from textwrap import dedent

import pytest

from services.backup.bundle import restore_script
from services.backup.crypto_gpg import encrypt_stream
from tests.backup_support import decrypt_object

OLD_APP_COMMIT = "a" * 40
INSTALLER_COMMIT = "f" * 40
ROOT = Path(__file__).resolve().parents[2]


def legacy_archive() -> bytes:
    entries = {
        ".env": b"DOMAIN=fixture.invalid\n",
        "database.sql.gz": gzip.compress(b"SELECT 1;\n"),
        "restore.sh": b"old restore script",
        "RESTORE.md": b"old guide",
    }
    components = []
    for component in ("task_repos", "user_files", "log_archive", "claude_accounts"):
        inner = io.BytesIO()
        content = b"unpublished work" if component == "task_repos" else b"session history"
        with tarfile.open(fileobj=inner, mode="w:gz") as archive:
            info = tarfile.TarInfo("data.txt")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        name = component + ".tar.gz"
        data = inner.getvalue()
        entries[name] = data
        components.append(
            {
                "name": component,
                "present": True,
                "file": name,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "files": 1,
            }
        )
    dump = entries["database.sql.gz"]
    manifest = {
        "tracker_commit": OLD_APP_COMMIT,
        "database": {
            "file": "database.sql.gz",
            "size": len(dump),
            "sha256": hashlib.sha256(dump).hexdigest(),
        },
        "components": components,
    }
    entries["manifest.json"] = json.dumps(manifest).encode()
    entries["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in entries.items()
    ).encode()
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo("tracker-backup-20261229T000000Z/" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return outer.getvalue()


def executable(path: Path, text: str) -> None:
    first, separator, body = text.partition("\n")
    path.write_text(first + separator + dedent(body))
    path.chmod(0o700)


class TestBackupExtraction:
    @pytest.mark.parametrize("compressed", [False, True])
    async def test_plain_and_gzip(self, tmp_path: Path, compressed: bool) -> None:
        payload = legacy_archive()
        if compressed:
            payload = gzip.compress(payload)
        encrypted = tmp_path / "fixture.gpg"
        await encrypt_stream(
            lambda output: output.write(payload),
            encrypted,
            passphrase="fixture",
            cancelled=threading.Event(),
        )

        bundle = decrypt_object(encrypted.read_bytes(), tmp_path / "out", passphrase="fixture")

        manifest = json.loads((bundle / "manifest.json").read_text())
        assert manifest["tracker_commit"] == OLD_APP_COMMIT
        assert (bundle / ".env").read_bytes() == b"DOMAIN=fixture.invalid\n"


class TestLegacyRestore:
    async def test_compatible_installer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_SHA", INSTALLER_COMMIT)
        script = tmp_path / "restore.sh"
        script.write_text(restore_script())
        encrypted = tmp_path / "legacy.tar.gpg"
        payload = legacy_archive()
        await encrypt_stream(
            lambda output: output.write(payload),
            encrypted,
            passphrase="fixture",
            cancelled=threading.Event(),
        )
        passphrase = tmp_path / "passphrase"
        passphrase.write_text("fixture\n")
        stubs = tmp_path / "bin"
        stubs.mkdir()
        executable(stubs / "id", "#!/bin/sh\necho 0\n")
        # Загрузка заменена локальным wrapper; он вызывает настоящие функции installer.
        wrapper = tmp_path / "installer-wrapper.sh"
        wrapper.write_text("""#!/bin/bash
    set -euo pipefail
    source "$CURRENT_INSTALLER"
    [ "$1" = --restore ] && [ "$3" = --ref ] && [ "$4" = "$OLD_APP_COMMIT" ]
    RESTORE_DIR="$2"
    INSTALL_DIR="$SANDBOX"
    _compose_project() { echo fixture; }
    validate_restore_dir
    step_restore_stream_volumes
    step_restore_legacy_accounts
    """)
        executable(
            stubs / "curl",
            """#!/bin/sh
    printf '%s\n' "$*" > "$SANDBOX/curl-args"
    while [ "$#" -gt 0 ]; do
      if [ "$1" = -o ]; then cp "$SANDBOX/installer-wrapper.sh" "$2"; exit 0; fi
      shift
    done
    exit 1
    """,
        )
        # Docker заменён локальными каталогами; расшифровка и сканер настоящие.
        executable(
            stubs / "docker",
            f"""#!{sys.executable}
    import json,os,subprocess,sys
    from pathlib import Path
    args=sys.argv[1:]
    if args[:2]==["volume","create"]:
        print(args[2]);sys.exit(0)
    assert args[:2]==["compose","run"],args
    restore=None;targets={{}}
    for index,arg in enumerate(args):
        if arg!="-v":continue
        source,destination,*_=args[index+1].split(":")
        if destination=="/restore":restore=Path(source)
        elif destination.startswith("/restore-target/"):
            name=destination.rsplit("/",1)[-1]
            targets[name]=str(Path(os.environ["SANDBOX"])/"volumes"/name)
    assert restore is not None
    mapping=Path(os.environ["SANDBOX"])/"targets.json"
    mapping.write_text(json.dumps(targets))
    sys.exit(subprocess.call([sys.executable,str(restore/".restore-stream.py"),
        str(Path(os.environ["SANDBOX"])/"second-pass"),"--targets",str(mapping),
        "--skip-database","--clear-targets"]))
    """,
        )
        with tempfile.TemporaryDirectory(prefix="gpg-") as home:
            environment = {
                **os.environ,
                "PATH": str(stubs) + os.pathsep + os.environ["PATH"],
                "GNUPGHOME": home,
                "BACKUP_PASSPHRASE_FILE": str(passphrase),
                "RESTORE_WORK_DIR": str(tmp_path / "metadata"),
                "CURRENT_INSTALLER": str(ROOT / "deploy/install.sh"),
                "OLD_APP_COMMIT": OLD_APP_COMMIT,
                "SANDBOX": str(tmp_path),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["bash", str(script), str(encrypted)],
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            finally:
                subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=environment, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        curl = (tmp_path / "curl-args").read_text()
        assert "/" + INSTALLER_COMMIT + "/deploy/install.sh" in curl
        assert OLD_APP_COMMIT not in curl
        assert (tmp_path / "volumes/task_repos/data.txt").read_bytes() == b"unpublished work"
        assert (tmp_path / "volumes/claude_accounts/data.txt").read_bytes() == b"session history"
        assert not list((tmp_path / "metadata").rglob("*.tar.gz"))
        assert not (tmp_path / "volumes/cliproxy_data").exists()
