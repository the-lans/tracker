"""
Одна политика отбора для архива и оценки места; неизвестное сохраняется.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
from pathlib import Path

from services.errors import ValidationError
from services.git_ops import _HARDENING_ARGS, _credential_environment
from services.git_snapshot import GitSnapshot

GIT_SELECTION_TIMEOUT_SECONDS = 15
DEPENDENCY_DIRECTORIES = frozenset({".venv", "venv", "node_modules"})
PROJECT_CACHES = frozenset({".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox"})
BUILD_MARKERS = {
    "target": ("Cargo.toml", "pom.xml"),
    "dist": ("package.json", "pyproject.toml", "setup.py"),
    "build": ("package.json", "pyproject.toml", "setup.py", "CMakeLists.txt"),
    ".next": ("package.json",),
    ".nuxt": ("package.json",),
}
SESSION_CACHE_DIRECTORIES = frozenset({"cache", "go-cache", "go-mod", "go-tmp"})
REPOSITORY_RUNTIME_DIRECTORIES = frozenset(
    {
        ".test-build-cache",
        ".test-build-cache-locks",
        ".test-run-locks",
        ".docker-image-cleanup",
        ".disk-maintenance",
        ".tracker-test-pool",
    }
)


def declared_cache(directory: Path) -> bool:
    marker = directory / "CACHEDIR.TAG"
    try:
        if marker.is_symlink() or not marker.is_file():
            return False
        with marker.open("rb") as stream:
            return stream.read(128).startswith(b"Signature: 8a477f597d28d172789f06886806bc55")
    except OSError:
        return False


class BackupSelection:
    def __init__(
        self,
        *,
        root: Path,
        component: str,
        excludes: tuple[str, ...] = (),
        expired_paths: tuple[str, ...] = (),
        archive_cutoff: float | None = None,
        file_cutoffs: dict[str, float] | None = None,
        protected_paths: tuple[str, ...] = (),
    ) -> None:
        self.root, self.component, self.excludes = root, component, excludes
        self._tracked: dict[Path, set[str] | None] = {}
        self._catalogs: dict[Path, bool] = {}
        self.expired_paths, self.archive_cutoff = frozenset(expired_paths), archive_cutoff
        self.file_cutoffs = file_cutoffs or {}
        self.protected_paths = frozenset(protected_paths)

    def excludes_path(self, relative: str) -> bool:
        # Возраст имеет приоритет над ссылками, содержимым и эвристикой кэшей.
        path = Path(relative)
        if any(parent.as_posix() in self.expired_paths for parent in (path, *path.parents)):
            return True
        if relative not in self.protected_paths:
            for prefix, cutoff in self.file_cutoffs.items():
                if path.is_relative_to(prefix):
                    candidate = self.root / relative
                    try:
                        if (
                            not candidate.is_symlink()
                            and candidate.is_file()
                            and candidate.stat().st_mtime < cutoff
                        ):
                            return True
                    except OSError:
                        pass
        if self.component == "log_archive" and self.archive_cutoff is not None:
            candidate = self.root / relative
            if candidate.name.startswith("node_logs-") and candidate.name.endswith(".jsonl.gz"):
                try:
                    if (
                        not candidate.is_symlink()
                        and candidate.is_file()
                        and candidate.stat().st_mtime < self.archive_cutoff
                    ):
                        return True
                except OSError:
                    pass
        if any(fnmatch.fnmatchcase(relative, pattern) for pattern in self.excludes):
            return True
        parts = Path(relative).parts
        if self.component == "task_repos":
            if parts[0] in REPOSITORY_RUNTIME_DIRECTORIES:
                return True
            path = self.root / relative
            generated = parts[-1] in DEPENDENCY_DIRECTORIES | PROJECT_CACHES
            markers = BUILD_MARKERS.get(parts[-1], ())
            generated |= any((path.parent / marker).is_file() for marker in markers)
            if generated:
                return self._ignored_dependencies(path)
        if self.component == "claude_sessions":
            if parts[-1] in SESSION_CACHE_DIRECTORIES:
                return True
            if len(parts) >= 3 and parts[-2] == "codex" and parts[-1] == "rulesync-cache":
                return self._catalog_rebuildable(self.root / relative, temporary=False)
            if len(parts) >= 4 and parts[-3:-1] == ("codex", ".tmp"):
                if parts[-1] in {".staging", "plugins", "plugins.sha"} or parts[-1].startswith(
                    "plugins-backup-"
                ):
                    return self._catalog_rebuildable(self.root / relative, temporary=True)
        return False

    def _ignored_dependencies(self, directory: Path) -> bool:
        if directory.is_symlink() or not directory.is_dir():
            return False
        for parent in directory.parents:
            if not parent.is_relative_to(self.root):
                break
            if not (parent / ".git").exists():
                continue
            tracked = self._tracked_files(parent)
            relative = directory.relative_to(parent).as_posix()
            if tracked is None or any(
                p == relative or p.startswith(relative + "/") for p in tracked
            ):
                return False
            try:
                result = self._git(parent, "check-ignore", "--quiet", "--no-index", "--", relative)
            except (OSError, subprocess.SubprocessError, ValidationError):
                return False
            return result.returncode == 0
        return False

    @staticmethod
    def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        snapshot = GitSnapshot(root)
        try:
            env = {**_credential_environment(), "GIT_OPTIONAL_LOCKS": "0"}

            def run(*command: str) -> subprocess.CompletedProcess[bytes]:
                return subprocess.run(
                    ["git", *_HARDENING_ARGS, *command],
                    cwd=snapshot.directory,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=GIT_SELECTION_TIMEOUT_SECONDS,
                    env=env,
                    check=False,
                )

            # Читаем только формат объектов из закреплённого конфига;
            # include, глобальный конфиг и конфиг рабочего репозитория не действуют.
            result = run(
                "config",
                "--file",
                str(snapshot.config_path),
                "--no-includes",
                "--get",
                "extensions.objectformat",
            )
            object_format = result.stdout.strip() if result.returncode == 0 else b"sha1"
            if object_format not in (b"sha1", b"sha256"):
                raise ValidationError("Некорректный формат Git-объектов")
            result = run(
                "init", "--bare", "--template=", f"--object-format={object_format.decode()}", "."
            )
            if result.returncode:
                return result
            # Объекты не нужны для ls-files/check-ignore; большой репозиторий
            # не копируется ради решения об исключении кэша.
            snapshot.capture(index_only=True)
            return run(
                "--git-dir",
                str(snapshot.directory),
                "--work-tree",
                str(root),
                "-c",
                "core.bare=false",
                *args,
            )
        finally:
            snapshot.close()

    def _tracked_files(self, root: Path) -> set[str] | None:
        if root not in self._tracked:
            try:
                result = self._git(root, "ls-files", "--cached", "-z")
                self._tracked[root] = (
                    set(os.fsdecode(result.stdout).rstrip("\0").split("\0"))
                    if result.returncode == 0
                    else None
                )
            except (OSError, subprocess.SubprocessError, ValidationError):
                self._tracked[root] = None
        return self._tracked[root]

    def _catalog_rebuildable(self, candidate: Path, *, temporary: bool) -> bool:
        home = candidate.parent.parent if temporary else candidate.parent
        if home not in self._catalogs:
            try:
                config = home / "config.toml"
                # Пользовательские плагины/прямые ссылки могут зависеть от кэша.
                referenced = config.exists() and any(
                    name in config.read_text() for name in (".tmp/", "rulesync-cache")
                )
                installed = home / "plugins"
                custom = installed.is_symlink() or (installed.exists() and any(installed.iterdir()))
                skills = home / "skills"
                linked = skills.is_symlink() or any(p.is_symlink() for p in skills.rglob("*"))
                self._catalogs[home] = not (
                    home.is_symlink()
                    or (home / ".tmp").is_symlink()
                    or config.is_symlink()
                    or referenced
                    or custom
                    or linked
                )
            except (OSError, UnicodeError):
                self._catalogs[home] = False
        return self._catalogs[home]
