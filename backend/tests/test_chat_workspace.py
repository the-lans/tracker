"""Общий код чатов: настоящий Git, повторное использование и файлы шаблонов."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat
from db.models.repositories import Repository, Template
from db.models.users import User
from services import chat_workspace
from services.chat_paths import repositories_directory, session_directory
from services.chat_workspace import prepare_chat_workspace, refresh_enabled_repositories
from services.git_ops import _run_git


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def origin_at(path: Path, branch: str = "main") -> Path:
    path.mkdir()
    git(path, "init", "-b", branch)
    git(path, "config", "user.email", "tester@example.com")
    git(path, "config", "user.name", "Tester")
    commit_code(path, "первая версия")
    return path


def commit_code(origin: Path, content: str) -> None:
    (origin / "code.txt").write_text(content)
    git(origin, "add", "code.txt")
    git(origin, "commit", "-m", content)


class TestSharedRepositories:
    @pytest.mark.parametrize("branch", ["main", "master", "release/next"])
    async def test_updates_wait_for_all_active_readers(
        self,
        *,
        tmp_path: Path,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        branch: str,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "tracker"))
        origin = origin_at(tmp_path / "origin", branch)
        repository = Repository(
            id=uuid.uuid4(),
            name="service",
            git_url=str(origin),
            default_branch=branch,
            available_for_chats=True,
        )
        db_session.add(repository)
        await db_session.commit()
        shared = repositories_directory() / "service"
        async with prepare_chat_workspace(db_session, redis_client, chat_id=uuid.uuid4()) as first:
            async with prepare_chat_workspace(
                db_session, redis_client, chat_id=uuid.uuid4()
            ) as second:
                assert first == second
                git(origin, "checkout", "-b", "updated/base")
                repository.default_branch = "updated/base"
                await db_session.commit()
                commit_code(origin, "вторая версия")
                await refresh_enabled_repositories(db_session, redis_client)
                assert shared.joinpath("code.txt").read_text() == "первая версия"
            await refresh_enabled_repositories(db_session, redis_client)
            assert shared.joinpath("code.txt").read_text() == "первая версия"
        await refresh_enabled_repositories(db_session, redis_client)
        assert shared.joinpath("code.txt").read_text() == "вторая версия"
        async with prepare_chat_workspace(db_session, redis_client, chat_id=uuid.uuid4()) as third:
            assert first[0].commit != third[0].commit
        assert shared.joinpath("code.txt").read_text() == "вторая версия"

    async def test_ready_repositories_need_no_fetch_or_clone(
        self,
        *,
        tmp_path: Path,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "tracker"))
        origin = origin_at(tmp_path / "origin")
        db_session.add(
            Repository(
                id=uuid.uuid4(),
                name="service",
                git_url=str(origin),
                default_branch="main",
                available_for_chats=True,
            )
        )
        await db_session.commit()
        await refresh_enabled_repositories(db_session, redis_client)
        shared = repositories_directory() / "service"
        inode = shared.stat().st_ino
        original = _run_git
        commands: list[str] = []

        async def local_git(*args: str, cwd: Path, env: dict[str, str]):  # type: ignore[no-untyped-def]
            commands.append(args[0])
            return await original(*args, cwd=cwd, env=env)

        monkeypatch.setattr(chat_workspace, "_run_git", local_git)
        chat_id = uuid.uuid4()
        for _ in range(2):
            async with prepare_chat_workspace(db_session, redis_client, chat_id=chat_id):
                assert shared.stat().st_ino == inode
        assert "fetch" not in commands and "clone" not in commands and "checkout" not in commands
        assert shared.is_dir()

    async def test_templates_are_local_to_session_and_missing_files_are_restored(
        self,
        *,
        tmp_path: Path,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
        current_user: User,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "tracker"))
        origin = origin_at(tmp_path / "origin")
        template = Template(
            id=uuid.uuid4(),
            name="Рабочий шаблон",
            created_by=current_user.id,
            files={
                "access_task.txt": "test-only-credential",
                "CLAUDE.md": "правила",
                ".claude/settings.json": {"example": True},
            },
        )
        ignored = Template(
            id=uuid.uuid4(),
            name="Не подключён",
            created_by=current_user.id,
            files={"ignored.txt": "Не копировать"},
        )
        db_session.add_all([template, ignored])
        await db_session.flush()
        db_session.add_all(
            [
                Repository(
                    id=uuid.uuid4(),
                    name="service",
                    git_url=str(origin),
                    default_branch="main",
                    available_for_chats=True,
                    default_template_id=template.id,
                ),
                Repository(
                    id=uuid.uuid4(),
                    name="ignored",
                    git_url=str(origin),
                    default_branch="main",
                    available_for_chats=False,
                    default_template_id=ignored.id,
                ),
            ]
        )
        await db_session.commit()
        first_id, second_id = uuid.uuid4(), uuid.uuid4()
        db_session.add(Chat(id=first_id, user_id=current_user.id, title="Диалог"))
        await db_session.commit()
        first, second = session_directory(first_id), session_directory(second_id)
        async with prepare_chat_workspace(db_session, redis_client, chat_id=first_id):
            assert (first / "access_task.txt").read_text() == "test-only-credential"
            assert not (first / "ignored.txt").exists()
            assert not (repositories_directory() / "service/access_task.txt").exists()
        (first / "access_task.txt").unlink()
        (first / "CLAUDE.md").write_text("пользовательские правила")
        await refresh_enabled_repositories(db_session, redis_client)
        assert (first / "access_task.txt").read_text() == "test-only-credential"
        (first / "access_task.txt").unlink()
        async with prepare_chat_workspace(db_session, redis_client, chat_id=first_id):
            assert (first / "access_task.txt").read_text() == "test-only-credential"
            assert (first / "CLAUDE.md").read_text() == "пользовательские правила"
        async with prepare_chat_workspace(db_session, redis_client, chat_id=second_id):
            assert (second / "CLAUDE.md").read_text() == "правила"
        assert git(repositories_directory() / "service", "status", "--porcelain") == ""

    async def test_reader_failure_does_not_leave_repository_locked(
        self,
        *,
        tmp_path: Path,
        db_session: AsyncSession,
        redis_client: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "tracker"))
        origin = origin_at(tmp_path / "origin")
        db_session.add(
            Repository(
                id=uuid.uuid4(),
                name="service",
                git_url=str(origin),
                default_branch="main",
                available_for_chats=True,
            )
        )
        await db_session.commit()
        with pytest.raises(RuntimeError, match="сбой ответа"):
            async with prepare_chat_workspace(db_session, redis_client, chat_id=uuid.uuid4()):
                raise RuntimeError("сбой ответа")
        commit_code(origin, "после сбоя")
        await refresh_enabled_repositories(db_session, redis_client)
        assert (repositories_directory() / "service/code.txt").read_text() == "после сбоя"
