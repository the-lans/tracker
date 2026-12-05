"""
Стабильный SSH-обработчик сохраняется при кодовом откате checkout.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

PRIVATE_EXECUTABLE_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

RUNTIME_DIRECTORY = Path(".deploy/notify-runtime")
LAUNCHER_FILE = Path(".deploy/ci_deploy.sh")
LEGACY_ENTRYPOINT = Path("deploy/ci_deploy.sh")
AUTHORIZED_KEYS_FILE = Path(".ssh/authorized_keys")
LAUNCHER_SOURCE = """#!/usr/bin/env bash
set -euo pipefail
export TRACKER_INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec bash "${TRACKER_INSTALL_DIR}/.deploy/notify-runtime/deploy/ci_deploy.sh"
"""

FILES = (
    "deploy/ci_deploy.sh",
    "deploy/install.sh",
    "scripts/deploy_notify.py",
    "scripts/rollback_migrations.py",
    "backend/services/deploy_templates.py",
    "backend/clients/telegram.py",
)


def install(root: Path, authorized_keys: Path) -> None:
    if not all((root / name).is_file() for name in FILES):
        return  # Старый релиз не заменяет уже установленный обработчик.
    runtime = root / RUNTIME_DIRECTORY
    for name in FILES:
        target = runtime / name
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        shutil.copy2(root / name, temporary)
        temporary.replace(target)
    launcher = root / LAUNCHER_FILE
    temporary = launcher.with_suffix(".tmp")
    temporary.write_text(LAUNCHER_SOURCE)
    temporary.chmod(PRIVATE_EXECUTABLE_MODE)
    temporary.replace(launcher)
    if authorized_keys.is_file():
        content = authorized_keys.read_text()
        updated = content.replace(
            f'command="{root / LEGACY_ENTRYPOINT}"',
            f'command="{launcher}"',
        )
        if updated != content:
            temporary = authorized_keys.with_suffix(".tracker-tmp")
            temporary.write_text(updated)
            temporary.chmod(PRIVATE_FILE_MODE)
            temporary.replace(authorized_keys)


if __name__ == "__main__":
    install(Path(sys.argv[1]), Path(os.environ["HOME"]) / AUTHORIZED_KEYS_FILE)
