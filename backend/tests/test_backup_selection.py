"""
Восстанавливаемый кэш исключается, исходники и пользовательские данные остаются.
"""

from __future__ import annotations

import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from services.backup.archive import ArchiveOptions, archive_directory
from services.backup.bundle import BundleSources
from services.backup.files import tree_size
from services.backup.runner import SPACE_FACTOR, SPACE_MARGIN_BYTES, required_space
from services.backup.selection import BackupSelection


def write(root: Path, name: str, content: str = "data") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


class TestBackupSelection:
    def test_runtime_cache(self, *, tmp_path: Path) -> None:
        write(tmp_path, ".test-build-cache/blobs/image", "x" * 10000)
        write(tmp_path, "RR-1/local.txt", "unique")
        write(tmp_path, "RR-1/.test-build-cache/custom.txt", "unique")
        selection = BackupSelection(root=tmp_path, component="task_repos")
        assert selection.excludes_path(".test-build-cache")
        assert not selection.excludes_path("RR-1/.test-build-cache")
        assert not BackupSelection(root=tmp_path, component="user_files").excludes_path(
            ".test-build-cache"
        )
        assert tree_size(tmp_path, selection=selection) == 12

    @pytest.mark.parametrize("tracked", [False, True])
    @pytest.mark.parametrize("object_format", ["sha1", "sha256"])
    @pytest.mark.parametrize("ignore_source", [".gitignore", ".git/info/exclude"])
    def test_ignored_dependencies(
        self,
        *,
        tmp_path: Path,
        tracked: bool,
        object_format: str,
        ignore_source: str,
    ) -> None:
        git(tmp_path, "init", f"--object-format={object_format}")
        write(tmp_path, ignore_source, ".venv/\nnode_modules/\n")
        write(tmp_path, ".venv/lib/package.py")
        write(tmp_path, "node_modules/pkg/index.js")
        write(tmp_path, "venv/unique.txt")
        if tracked:
            git(tmp_path, "add", "--force", ".venv/lib/package.py")
        selection = BackupSelection(root=tmp_path, component="task_repos")
        assert selection.excludes_path(".venv") is not tracked
        assert selection.excludes_path("node_modules")
        assert not selection.excludes_path("venv")
        assert not BackupSelection(root=tmp_path, component="user_files").excludes_path(".venv")

    def test_git_failure(self, *, tmp_path: Path) -> None:
        write(tmp_path, ".git/HEAD", "broken")
        write(tmp_path, ".venv/lib/package.py")
        assert not BackupSelection(root=tmp_path, component="task_repos").excludes_path(".venv")

    @pytest.mark.parametrize("linked", ["info", "info/exclude"])
    def test_exclude_symlink(self, *, tmp_path: Path, linked: str) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        git(repo, "init")
        write(repo, ".venv/lib/package.py")
        external = write(tmp_path, "external/exclude", ".venv/\n")
        if linked == "info":
            for path in (repo / ".git/info").iterdir():
                path.unlink()
            (repo / ".git/info").rmdir()
            (repo / ".git/info").symlink_to(external.parent)
        else:
            (repo / ".git/info/exclude").unlink()
            (repo / ".git/info/exclude").symlink_to(external)
        assert not BackupSelection(root=tmp_path, component="task_repos").excludes_path(".venv")

    @pytest.mark.parametrize("missing", ["info", "info/exclude"])
    def test_missing_local_exclude(self, *, tmp_path: Path, missing: str) -> None:
        git(tmp_path, "init")
        (tmp_path / ".git/info/exclude").unlink()
        if missing == "info":
            (tmp_path / ".git/info").rmdir()
        write(tmp_path, ".gitignore", ".venv/\n")
        write(tmp_path, ".venv/lib/package.py")
        assert BackupSelection(root=tmp_path, component="task_repos").excludes_path(".venv")

    @pytest.mark.parametrize("config_source", ["global", "system", "local_include", "environment"])
    def test_git_config_isolation(
        self,
        *,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        config_source: str,
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        git(repo, "init")
        write(repo, "node_modules/unique.txt", "unique")
        write(repo, ".venv/lib/package.py")
        write(repo, ".gitignore", ".venv/\n")
        ignored = write(tmp_path, "external.ignore", "node_modules/\n")
        config = write(tmp_path, "external.config", f"[core]\nexcludesFile = {ignored}\n")
        if config_source == "global":
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        elif config_source == "system":
            monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))
            monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
        elif config_source == "local_include":
            git(repo, "config", "include.path", str(config))
        else:
            monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
            monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
            monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(ignored))
        before = (repo / ".git/config").read_bytes()
        selection = BackupSelection(root=tmp_path, component="task_repos")
        assert not selection.excludes_path("repo/node_modules")
        assert selection.excludes_path("repo/.venv")
        assert (repo / ".git/config").read_bytes() == before

    @pytest.mark.parametrize("reference", ["none", "config", "skills", "skills-root", "installed"])
    def test_codex_references(self, *, tmp_path: Path, reference: str) -> None:
        home = tmp_path / "chats/id/codex"
        write(home, ".tmp/plugins/repo/file")
        write(home, ".tmp/plugins.sha", "sha")
        write(home, "rulesync-cache/generated.txt")
        if reference == "config":
            write(home, "config.toml", 'path=".tmp/plugins/custom"')
        elif reference == "skills":
            (home / "skills").mkdir()
            os.symlink(home / ".tmp/plugins", home / "skills/custom")
        elif reference == "installed":
            write(home, "plugins/custom/source.txt", "unique")
        elif reference == "skills-root":
            os.symlink(home / ".tmp/plugins", home / "skills")
        selection = BackupSelection(root=tmp_path, component="claude_sessions")
        assert selection.excludes_path("chats/id/codex/.tmp/plugins") is (reference == "none")
        assert selection.excludes_path("chats/id/codex/.tmp/plugins.sha") is (reference == "none")
        assert selection.excludes_path("chats/id/codex/rulesync-cache") is (reference == "none")
        assert not selection.excludes_path("chats/id/codex/.tmp/plugins-custom-config.json")

    def test_build_outputs(self, *, tmp_path: Path) -> None:
        git(tmp_path, "init")
        write(tmp_path, ".gitignore", "build/\ndist/\ntarget/\n")
        write(tmp_path, "build/source.txt", "unique")
        assert not BackupSelection(root=tmp_path, component="task_repos").excludes_path("build")
        write(tmp_path, "package.json", "{}")
        assert BackupSelection(root=tmp_path, component="task_repos").excludes_path("build")
        write(tmp_path, "target/main.rs", "unique")
        assert not BackupSelection(root=tmp_path, component="task_repos").excludes_path("target")
        write(tmp_path, "Cargo.toml", "[package]")
        assert BackupSelection(root=tmp_path, component="task_repos").excludes_path("target")

    @pytest.mark.parametrize("ignore_source", [".gitignore", ".git/info/exclude"])
    def test_archive_selection(self, *, tmp_path: Path, ignore_source: str) -> None:
        root = tmp_path / "task_repos"
        repo = root / "RR-1/repo"
        repo.mkdir(parents=True)
        git(repo, "init")
        write(repo, ignore_source, ".venv/\n")
        write(repo, "source.py", "uncommitted source")
        write(repo, "report.txt", "untracked report")
        write(repo, ".venv/lib/python/site-packages/pkg.py", "x" * 10000)
        target = tmp_path / "backup.tar.gz"
        expected = tree_size(root, selection=BackupSelection(root=root, component="task_repos"))
        stats = archive_directory(root, target, component="task_repos", options=ArchiveOptions())
        with tarfile.open(target) as tar:
            names = tar.getnames()
            assert "./RR-1/repo/source.py" in names
            assert "./RR-1/repo/report.txt" in names
            assert "./RR-1/repo/.git/HEAD" in names
            assert not any("/.venv" in name for name in names)
        assert stats.bytes == expected
        assert stats.excluded_paths == ["RR-1/repo/.venv"]
        assert (
            required_space(BundleSources.at(tmp_path))
            == int(expected * SPACE_FACTOR) + SPACE_MARGIN_BYTES
        )

    def test_explicit_exclusions(self, *, tmp_path: Path) -> None:
        root = tmp_path / "source"
        root.mkdir()
        write(root, "secret.cache", "rebuildable")
        write(root, "keep.txt", "unique")
        os.symlink("keep.txt", root / "link.cache")
        target = tmp_path / "out.tar.gz"
        stats = archive_directory(
            root, target, component="user_files", options=ArchiveOptions(excludes=("*.cache",))
        )
        assert stats.bytes == 6
        assert set(stats.excluded_paths) == {"secret.cache", "link.cache"}
        assert (
            tree_size(
                root,
                selection=BackupSelection(root=root, component="user_files", excludes=("*.cache",)),
            )
            == 6
        )
