"""
Git-сервер подтверждает публикацию; локальные изменения и stash сохраняются.
"""

import subprocess
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import RepositoryRole, TaskStatus
from db.models.repositories import Repository
from db.models.tasks import TaskRepository
from services.errors import ConflictError
from services.repository_cleanup_safety import remove_published_clones
from tests.factories import make_task


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


class TestPublishedClones:
    @pytest.mark.parametrize("change", ["published", "commit", "untracked", "ignored", "stash"])
    async def test_publication_is_required(
        self, db_session: AsyncSession, tmp_path: Path, change: str
    ) -> None:
        task = await make_task(db_session, status=TaskStatus.DONE)
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
        root = tmp_path / task.code
        root.mkdir()
        repo_dir = root / "repo"
        subprocess.run(
            ["git", "clone", str(remote), str(repo_dir)], capture_output=True, check=True
        )
        git(repo_dir, "config", "user.name", "Test")
        git(repo_dir, "config", "user.email", "test@example.com")
        (repo_dir / "source.py").write_text("base")
        (repo_dir / ".gitignore").write_text(".env\n")
        git(repo_dir, "add", ".")
        git(repo_dir, "commit", "-m", "base")
        git(repo_dir, "push", "origin", "HEAD")
        if change == "commit":
            (repo_dir / "source.py").write_text("local")
            git(repo_dir, "commit", "-am", "unpublished")
        elif change == "untracked":
            (repo_dir / "note.txt").write_text("keep")
        elif change == "ignored":
            (repo_dir / ".env").write_text("local")
        elif change == "stash":
            (repo_dir / "source.py").write_text("stashed")
            git(repo_dir, "stash")
        repository = Repository(name="repo", git_url=str(remote))
        db_session.add(repository)
        await db_session.flush()
        db_session.add(
            TaskRepository(
                task_id=task.id,
                repository_id=repository.id,
                branch_name="master",
                base_branch="master",
                role=RepositoryRole.READ_WRITE,
            )
        )
        await db_session.commit()
        if change == "published":
            await remove_published_clones(db_session, task, root)
            assert not repo_dir.exists()
        else:
            with pytest.raises(ConflictError):
                await remove_published_clones(db_session, task, root)
            assert repo_dir.exists()
