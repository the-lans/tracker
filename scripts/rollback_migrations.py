"""
Сохранить только явно совместимые миграции для кодового отката без downgrade.
"""

from __future__ import annotations

import ast
import io
import subprocess
import sys
import tarfile
from pathlib import Path

MIGRATIONS_DIRECTORY = Path("alembic/versions")
MIGRATION_FILE_PATTERN = "*.py"
MIGRATION_SUFFIX = ".py"


def metadata(source: str) -> dict[str, object]:
    values: dict[str, object] = {}
    for node in ast.parse(source).body:
        name = None
        value = None
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, value = node.target.id, node.value
        if name in ("revision", "down_revision", "backward_compatible") and value is not None:
            values[name] = ast.literal_eval(value)
    return values


def compatible_files(root: Path, target: str, revisions: list[str]) -> list[Path]:
    archive = subprocess.check_output(
        ["git", "-C", str(root), "archive", target, str(MIGRATIONS_DIRECTORY)]
    )
    known: set[object] = set()
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        for entry in files:
            stream = (
                files.extractfile(entry)
                if entry.isfile() and entry.name.endswith(MIGRATION_SUFFIX)
                else None
            )
            if stream:
                known.add(metadata(stream.read().decode()).get("revision"))
    current: dict[str, tuple[Path, dict[str, object]]] = {}
    for path in (root / MIGRATIONS_DIRECTORY).glob(MIGRATION_FILE_PATTERN):
        item = metadata(path.read_text())
        revision = item.get("revision")
        if isinstance(revision, str):
            current[revision] = (path, item)
    preserved: dict[str, Path] = {}
    visiting: set[str] = set()

    def visit(revision: str) -> None:
        if revision in known or revision in preserved:
            return
        if revision in visiting or revision not in current:
            raise ValueError("Неизвестная или циклическая ревизия")
        visiting.add(revision)
        path, item = current[revision]
        if item.get("backward_compatible") is not True:
            raise ValueError("Миграция не объявлена обратно совместимой")
        parents = item.get("down_revision")
        if isinstance(parents, str):
            visit(parents)
        elif isinstance(parents, tuple) and all(isinstance(x, str) for x in parents):
            for parent in parents:
                visit(parent)
        else:
            raise ValueError("Не найдена общая ревизия")
        preserved[revision] = path

    for revision in revisions:
        visit(revision)
    return list(preserved.values())


def prepare(root: Path, target: str, revisions: list[str], destination: Path) -> None:
    files = compatible_files(root, target, revisions)
    destination.mkdir(parents=True, exist_ok=True)
    for old in destination.glob(MIGRATION_FILE_PATTERN):
        old.unlink()
    for source in files:
        (destination / source.name).write_bytes(source.read_bytes())


if __name__ == "__main__":
    try:
        prepare(Path(sys.argv[1]), sys.argv[2], sys.argv[4:], Path(sys.argv[3]))
    except (ValueError, SyntaxError, OSError, subprocess.SubprocessError):
        print("Не удалось подтвердить совместимость схемы с версией отката", file=sys.stderr)
        sys.exit(1)
