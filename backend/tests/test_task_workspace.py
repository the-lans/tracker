"""
Тесты `services/task_workspace.py`: клон репозиториев задачи, файлы
шаблона, push по завершении (разделы 1.2, 3.1, 11.3, 17.4 ТЗ).

Origin — локальный bare-репозиторий (файловый transport git), как в
`test_git_ops.py`.
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from db.models.enums import (
    MergeStatus,
    ParentSummaryStatus,
    RepositoryRole,
    TaskStatus,
)
from db.models.repositories import Repository, Template
from db.models.tasks import Task, TaskParentSummary, TaskRepository
from services.distributed_lock import LockNotAcquiredError, acquire_task_operation_lock
from services.errors import ConflictError, ExternalServiceError, ValidationError
from services.task_cleanup import cleanup_task_repositories
from services.task_workspace import (
    added_repositories_notice,
    build_branch_name,
    clone_missing_repositories,
    prepare_task_workspace,
    push_task_workspace,
)
from services.workspace_templates import write_template_files
from tests.factories import make_task, make_user

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

_GIT_AUTHOR_ARGS = ["-c", "user.email=test@example.com", "-c", "user.name=Test"]


def _run(*args: str, cwd: Path) -> str:
    result = subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout


def _init_bare_origin(tmp_path: Path, name: str) -> Path:
    origin = tmp_path / f"{name}.git"
    _run("git", "init", "--bare", "--initial-branch=main", str(origin), cwd=tmp_path)
    seed_dir = tmp_path / f"{name}-seed"
    _run("git", "clone", str(origin), str(seed_dir), cwd=tmp_path)
    (seed_dir / "README.md").write_text("исходный файл\n")
    _run("git", "add", "README.md", cwd=seed_dir)
    _run("git", *_GIT_AUTHOR_ARGS, "commit", "-m", "начальный коммит", cwd=seed_dir)
    _run("git", "push", "origin", "main", cwd=seed_dir)
    return origin


async def _make_task(db_session: AsyncSession) -> Task:
    return await make_task(db_session)


async def _attach_repository(
    db_session: AsyncSession,
    *,
    task: Task,
    origin: Path,
    name: str,
    role: RepositoryRole,
    template: Template | None = None,
) -> TaskRepository:
    repository = Repository(
        name=name,
        git_url=str(origin),
        default_template_id=template.id if template else None,
    )
    db_session.add(repository)
    await db_session.flush()
    task_repository = TaskRepository(
        task_id=task.id,
        repository_id=repository.id,
        role=role,
        branch_name=build_branch_name(task.code),
        base_branch="main",
    )
    db_session.add(task_repository)
    await db_session.flush()
    return task_repository


async def _make_template(db_session: AsyncSession, files: dict[str, object]) -> Template:
    owner = await make_user(db_session)
    template = Template(name=f"tpl-{uuid.uuid4().hex[:6]}", files=files, created_by=owner.id)
    db_session.add(template)
    await db_session.flush()
    return template


async def test_prepare_clones_repositories_on_task_branch(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task(db_session)
    origin = _init_bare_origin(tmp_path, "backend")
    await _attach_repository(
        db_session,
        task=task,
        origin=origin,
        name="backend",
        role=RepositoryRole.READ_WRITE,
    )

    root = await prepare_task_workspace(db_session, task=task, repos_root=tmp_path / "repos")

    assert root == tmp_path / "repos" / task.code
    branch = _run("git", "branch", "--show-current", cwd=root / "backend").strip()
    assert branch == f"feature/{task.code}"


async def test_prepare_writes_template_files_to_task_root_not_into_repository(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task(db_session)
    template = await _make_template(
        db_session,
        {
            "CLAUDE.md": "# правила\n",
            ".claude/commands/deploy.md": "Задеплой $1\n",
            ".claude/settings.json": {"permissions": {"allow": ["Bash(git:*)"]}},
        },
    )
    await _attach_repository(
        db_session,
        task=task,
        origin=_init_bare_origin(tmp_path, "backend"),
        name="backend",
        role=RepositoryRole.READ_WRITE,
        template=template,
    )

    root = await prepare_task_workspace(db_session, task=task, repos_root=tmp_path / "repos")

    assert (root / ".claude/commands/deploy.md").read_text() == "Задеплой $1\n"
    assert '"Bash(git:*)"' in (root / ".claude/settings.json").read_text()
    assert not (root / "backend" / "CLAUDE.md").exists()
    assert _run("git", "status", "--porcelain", cwd=root / "backend") == ""


async def test_prepare_is_idempotent_and_keeps_agent_changes(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    task = await _make_task(db_session)
    template = await _make_template(db_session, {"CLAUDE.md": "из шаблона\n"})
    await _attach_repository(
        db_session,
        task=task,
        origin=_init_bare_origin(tmp_path, "backend"),
        name="backend",
        role=RepositoryRole.READ_WRITE,
        template=template,
    )
    repos_root = tmp_path / "repos"
    root = await prepare_task_workspace(db_session, task=task, repos_root=repos_root)
    (root / "CLAUDE.md").write_text("правка агента\n")
    (root / "backend" / "work.txt").write_text("незакоммиченная работа\n")

    # Повторная подготовка (перезапуск после failed) — без повторного клона.
    await prepare_task_workspace(db_session, task=task, repos_root=repos_root)

    assert (root / "CLAUDE.md").read_text() == "правка агента\n"
    assert (root / "backend" / "work.txt").exists()


@pytest.mark.parametrize("unsafe_path", ["/etc/passwd", "../outside.md", "a/../../b"])
def test_write_template_files_rejects_paths_outside_root(
    tmp_path: Path,
    unsafe_path: str,
) -> None:
    with pytest.raises(ValidationError):
        write_template_files(tmp_path, {unsafe_path: "x"})


async def test_push_pushes_read_write_repositories_and_marks_them_pushed(
    db_session: AsyncSession,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    task = await _make_task(db_session)
    rw_origin = _init_bare_origin(tmp_path, "backend")
    ro_origin = _init_bare_origin(tmp_path, "docs")
    rw = await _attach_repository(
        db_session,
        task=task,
        origin=rw_origin,
        name="backend",
        role=RepositoryRole.READ_WRITE,
    )
    ro = await _attach_repository(
        db_session,
        task=task,
        origin=ro_origin,
        name="docs",
        role=RepositoryRole.READ_ONLY,
    )
    repos_root = tmp_path / "repos"
    root = await prepare_task_workspace(db_session, task=task, repos_root=repos_root)
    (root / "backend" / "feature.txt").write_text("результат задачи\n")
    _run("git", "add", "feature.txt", cwd=root / "backend")
    _run("git", *_GIT_AUTHOR_ARGS, "commit", "-m", "работа агента", cwd=root / "backend")

    await push_task_workspace(
        db_session,
        task=task,
        repos_root=repos_root,
        redis_client=redis_client,
    )

    branch = f"feature/{task.code}"
    assert _run("git", "branch", "--list", branch, cwd=rw_origin).strip() == branch
    assert _run("git", "branch", "--list", branch, cwd=ro_origin).strip() == ""
    assert rw.merge_status is MergeStatus.PUSHED
    assert rw.pushed_at is not None
    assert ro.merge_status is MergeStatus.NOT_PUSHED


async def test_push_refuses_while_another_push_holds_the_lock(
    db_session: AsyncSession,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    task = await _make_task(db_session)

    async with acquire_task_operation_lock(redis_client, task_id=task.id, operation="git_push"):
        with pytest.raises(LockNotAcquiredError):
            await push_task_workspace(
                db_session,
                task=task,
                repos_root=tmp_path,
                redis_client=redis_client,
            )


class TestCleanupAndReclone:
    async def test_cleanup_then_prepare_reclones(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task(db_session)
        task.status = TaskStatus.FAILED
        origin = _init_bare_origin(tmp_path, "backend")
        await _attach_repository(
            db_session,
            task=task,
            origin=origin,
            name="backend",
            role=RepositoryRole.READ_WRITE,
        )
        repos_root = tmp_path / "repos"
        root = await prepare_task_workspace(db_session, task=task, repos_root=repos_root)
        user_files = tmp_path / "user-files" / task.code
        user_files.mkdir(parents=True)

        await cleanup_task_repositories(db_session, task=task, repos_root=repos_root)

        assert not root.exists()
        assert user_files.exists()
        assert task.repo_cleaned_at is not None

        await prepare_task_workspace(db_session, task=task, repos_root=repos_root)

        assert (root / "backend" / "README.md").exists()
        assert task.repo_cleaned_at is None

    async def test_cleanup_is_repeatable(self, db_session: AsyncSession, tmp_path: Path) -> None:
        task = await _make_task(db_session)
        task.status = TaskStatus.DONE

        await cleanup_task_repositories(db_session, task=task, repos_root=tmp_path)
        await cleanup_task_repositories(db_session, task=task, repos_root=tmp_path)

        assert task.repo_cleaned_at is not None

    @pytest.mark.parametrize(
        "status",
        [TaskStatus.NEW, TaskStatus.QUEUED, TaskStatus.IN_PROGRESS, TaskStatus.PAUSED],
    )
    async def test_cleanup_requires_terminal_status(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        status: TaskStatus,
    ) -> None:
        task = await _make_task(db_session)
        task.status = status
        (tmp_path / task.code).mkdir()

        with pytest.raises(ConflictError):
            await cleanup_task_repositories(db_session, task=task, repos_root=tmp_path)

        assert (tmp_path / task.code).exists()
        assert task.repo_cleaned_at is None


class TestCleanupDuringParentSummary:
    @pytest.mark.parametrize(
        ("summary_status", "child_status", "allowed"),
        [
            (ParentSummaryStatus.PENDING, TaskStatus.IN_PROGRESS, False),
            (ParentSummaryStatus.PENDING, TaskStatus.FAILED, True),
            (ParentSummaryStatus.READY, TaskStatus.IN_PROGRESS, True),
        ],
        ids=["summary_running", "child_stopped", "summary_ready"],
    )
    async def test_parent_cleanup(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        summary_status: ParentSummaryStatus,
        child_status: TaskStatus,
        allowed: bool,
    ) -> None:
        """
        Пока сессия родителя пересказывает историю (ответвление работает в
        его директории), очистка папки родителя запрещена.
        """
        parent = await _make_task(db_session)
        parent.status = TaskStatus.DONE
        child = await _make_task(db_session)
        child.status = child_status
        db_session.add(
            TaskParentSummary(
                parent_task_id=parent.id,
                child_task_id=child.id,
                status=summary_status,
            ),
        )
        await db_session.flush()
        (tmp_path / parent.code).mkdir()

        if allowed:
            await cleanup_task_repositories(db_session, task=parent, repos_root=tmp_path)
        else:
            with pytest.raises(ConflictError, match="пересказывает"):
                await cleanup_task_repositories(db_session, task=parent, repos_root=tmp_path)

        assert (tmp_path / parent.code).exists() is not allowed


class TestCloneMissingRepositories:
    """Раздел 3.2: репозиторий, добавленный к задаче после создания."""

    async def test_first_clone_is_marked_and_reported(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task(db_session)
        task_repository = await _attach_repository(
            db_session,
            task=task,
            origin=_init_bare_origin(tmp_path, "backend"),
            name="backend",
            role=RepositoryRole.READ_ONLY,
        )
        repos_root = tmp_path / "repos"

        cloned = await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
        again = await clone_missing_repositories(db_session, task=task, repos_root=repos_root)

        assert [pair[0].id for pair in cloned] == [task_repository.id]
        assert task_repository.cloned_at is not None
        assert again == []

    async def test_reclone_after_cleanup_is_not_new(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task(db_session)
        await _attach_repository(
            db_session,
            task=task,
            origin=_init_bare_origin(tmp_path, "backend"),
            name="backend",
            role=RepositoryRole.READ_WRITE,
        )
        repos_root = tmp_path / "repos"
        await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
        shutil.rmtree(repos_root / task.code / "backend")

        cloned = await clone_missing_repositories(db_session, task=task, repos_root=repos_root)

        assert cloned == []
        assert (repos_root / task.code / "backend" / ".git").exists()

    async def test_added_repository_brings_its_template(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        task = await _make_task(db_session)
        repos_root = tmp_path / "repos"
        await _attach_repository(
            db_session,
            task=task,
            origin=_init_bare_origin(tmp_path, "backend"),
            name="backend",
            role=RepositoryRole.READ_WRITE,
        )
        await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
        template = await _make_template(db_session, {"CLAUDE.md": "правила фронтенда\n"})
        await _attach_repository(
            db_session,
            task=task,
            origin=_init_bare_origin(tmp_path, "frontend"),
            name="frontend",
            role=RepositoryRole.READ_ONLY,
            template=template,
        )

        cloned = await clone_missing_repositories(db_session, task=task, repos_root=repos_root)

        assert [pair[1].name for pair in cloned] == ["frontend"]
        assert (repos_root / task.code / "CLAUDE.md").read_text() == "правила фронтенда\n"

    @pytest.mark.parametrize("tolerate_errors", [True, False])
    async def test_clone_failure(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        *,
        tolerate_errors: bool,
    ) -> None:
        task = await _make_task(db_session)
        task_repository = await _attach_repository(
            db_session,
            task=task,
            origin=tmp_path / "missing.git",
            name="missing",
            role=RepositoryRole.READ_ONLY,
        )
        repos_root = tmp_path / "repos"

        if tolerate_errors:
            cloned = await clone_missing_repositories(
                db_session,
                task=task,
                repos_root=repos_root,
                tolerate_errors=True,
            )
            assert cloned == []
        else:
            with pytest.raises(ExternalServiceError):
                await clone_missing_repositories(db_session, task=task, repos_root=repos_root)
        assert task_repository.cloned_at is None


class TestAddedRepositoriesNotice:
    def test_lists_name_role_and_path(self) -> None:
        repository = Repository(name="frontend", git_url="git@example.com:frontend.git")
        task_repository = TaskRepository(role=RepositoryRole.READ_ONLY)

        notice = added_repositories_notice(Path("/repos/RR-1"), [(task_repository, repository)])

        assert notice is not None
        assert "- frontend (read-only, changes are not pushed): /repos/RR-1/frontend" in notice

    def test_nothing_added(self) -> None:
        assert added_repositories_notice(Path("/repos/RR-1"), []) is None


class TestGitIdentity:
    async def test_owner_identity_on_new_and_existing_clone(
        self, db_session: AsyncSession, tmp_path: Path
    ) -> None:
        from db.models.repositories import Repository
        from services.git_ops import GIT_IDENTITY_EMAIL, GIT_IDENTITY_NAME
        from tests.git_support import init_bare_origin, run

        origin = init_bare_origin(tmp_path)
        owner = await make_user(db_session)
        owner.git_user_name, owner.git_user_email = "Ilya Vishinsky", "thelans@apexplay.games"
        task = await make_task(db_session, created_by=owner.id)
        repository = Repository(name="identity", git_url=str(origin))
        db_session.add(repository)
        await db_session.flush()
        attached = TaskRepository(
            task_id=task.id,
            repository_id=repository.id,
            role=RepositoryRole.READ_WRITE,
            branch_name=build_branch_name(task.code),
            base_branch="main",
        )
        db_session.add(attached)
        await db_session.commit()
        root = await prepare_task_workspace(db_session, task=task, repos_root=tmp_path / "repos")
        repo = root / repository.name
        assert run("git", "config", "--local", "user.name", cwd=repo).strip() == "Ilya Vishinsky"
        assert (
            run("git", "config", "--local", "user.email", cwd=repo).strip()
            == "thelans@apexplay.games"
        )
        run(
            "git",
            "-c",
            "user.useConfigOnly=true",
            "commit",
            "--allow-empty",
            "-m",
            "account identity",
            cwd=repo,
        )
        assert (
            run("git", "log", "-1", "--format=%an <%ae>|%cn <%ce>", cwd=repo).strip()
            == "Ilya Vishinsky <thelans@apexplay.games>|Ilya Vishinsky <thelans@apexplay.games>"
        )
        before = run("git", "rev-parse", "HEAD", cwd=repo)
        owner.git_user_name, owner.git_user_email = "New Name", "new@example.com"
        await db_session.commit()
        await clone_missing_repositories(db_session, task=task, repos_root=tmp_path / "repos")
        assert run("git", "config", "--local", "user.name", cwd=repo).strip() == "New Name"
        assert run("git", "rev-parse", "HEAD", cwd=repo) == before
        owner.git_user_name = owner.git_user_email = None
        await db_session.commit()
        await clone_missing_repositories(db_session, task=task, repos_root=tmp_path / "repos")
        assert run("git", "config", "--local", "user.name", cwd=repo).strip() == GIT_IDENTITY_NAME
        assert run("git", "config", "--local", "user.email", cwd=repo).strip() == GIT_IDENTITY_EMAIL
