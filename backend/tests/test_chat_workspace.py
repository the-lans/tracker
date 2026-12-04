"""Снимок чата фиксирует код и не зависит от последующих обновлений."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository
from services.chat_workspace import prepare_snapshot, remove_snapshot, snapshot_root


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize("branch", ["main", "master", "release/next"])
async def test_snapshots_remain_at_pinned_commits(
    tmp_path: Path,
    db_session: AsyncSession,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path / "tracker"))
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", branch)
    git(origin, "config", "user.email", "tester@example.com")
    git(origin, "config", "user.name", "Tester")
    (origin / "code.txt").write_text("первая версия")
    git(origin, "add", "code.txt")
    git(origin, "commit", "-m", "first")
    repository = Repository(
        id=uuid.uuid4(),
        name="service",
        git_url=str(origin),
        default_branch=branch,
        available_for_chats=True,
    )
    ignored = Repository(
        id=uuid.uuid4(), name="ignored", git_url=str(origin), available_for_chats=False
    )
    db_session.add_all([repository, ignored])
    await db_session.commit()
    chat_id, first_id, second_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    first = await prepare_snapshot(db_session, redis_client, chat_id=chat_id, run_id=first_id)
    git(origin, "checkout", "-b", "updated/base")
    repository.default_branch = "updated/base"
    await db_session.commit()
    (origin / "code.txt").write_text("вторая версия")
    git(origin, "add", "code.txt")
    git(origin, "commit", "-m", "second")
    second = await prepare_snapshot(db_session, redis_client, chat_id=chat_id, run_id=second_id)
    assert len(first) == len(second) == 1
    assert first[0].commit != second[0].commit
    assert (snapshot_root(chat_id, first_id) / "service/code.txt").read_text() == "первая версия"
    assert (snapshot_root(chat_id, second_id) / "service/code.txt").read_text() == "вторая версия"
    remove_snapshot(chat_id, first_id)
    assert not snapshot_root(chat_id, first_id).exists()
    assert snapshot_root(chat_id, second_id).exists()
