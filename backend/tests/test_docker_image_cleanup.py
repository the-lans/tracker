"""
Политика использования, защита зависимостей и безопасное удаление образов.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.docker_images import DockerImageState
from db.models.enums import (
    NodeType,
    PeriodicRunStatus,
    PeriodicScheduleType,
    RepositoryRole,
    ScriptLanguage,
)
from db.models.periodic import PeriodicTask
from db.models.pipelines import Node
from db.models.repositories import Repository
from db.models.tasks import TaskRepository
from db.models.test_runs import TestRun
from db.models.users import User
from db.session import async_session_factory, engine
from services import docker_image_cleanup as cleanup
from services import docker_image_protection as protection
from services.docker_image_cleanup import Observation, event_key, observe
from services.docker_image_inventory import DockerImages
from services.test_profile_types import TestProfile as Profile
from services.test_runs import project_name, run_directory
from tasks import periodic
from tests.factories import make_task

NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)
IMAGE = "sha256:" + "a" * 64
TAG = "obsolete:test"
ANCHOR = {"Type": "network", "Action": "create", "timeNano": 123, "Actor": {"ID": "anchor"}}


def inventory() -> dict[str, Any]:
    return {"Id": IMAGE, "RepoTags": [TAG], "Labels": {}, "Created": 1}


def usage_event(reference: str = TAG) -> dict[str, Any]:
    return {
        "Type": "container",
        "Action": "destroy",
        "timeNano": int(NOW.timestamp()) * 1_000_000_000,
        "Actor": {"ID": "ephemeral", "Attributes": {"image": reference}},
    }


def previous() -> Observation:
    return Observation(
        cursor=event_key(ANCHOR),
        observed_at=NOW - timedelta(minutes=1),
        unused_since={IMAGE: NOW - timedelta(days=8)},
    )


class TestObservation:
    def test_creation_date_is_not_usage(self) -> None:
        state, reset = observe(
            Observation(), images=[inventory()], containers=[], events=[ANCHOR], now=NOW
        )
        assert reset
        assert state.unused_since == {IMAGE: NOW}

    def test_complete_history_keeps_clock(self) -> None:
        state, reset = observe(
            previous(), images=[inventory()], containers=[], events=[ANCHOR], now=NOW
        )
        assert not reset
        assert state.unused_since[IMAGE] == NOW - timedelta(days=8)

    def test_ephemeral_container_restarts_clock(self) -> None:
        state, reset = observe(
            previous(), images=[inventory()], containers=[], events=[ANCHOR, usage_event()], now=NOW
        )
        assert not reset
        assert state.unused_since[IMAGE] == NOW

    @pytest.mark.parametrize(
        "events",
        [
            [],
            [usage_event()],
            [ANCHOR, {"Type": "image", "Action": "tag"}],
            [ANCHOR, usage_event("missing:old")],
        ],
    )
    def test_uncertain_history_restarts_clock(self, events: list[dict[str, Any]]) -> None:
        state, reset = observe(
            previous(), images=[inventory()], containers=[], events=events, now=NOW
        )
        assert reset
        assert state.unused_since[IMAGE] == NOW

    @pytest.mark.parametrize("running", [False, True])
    def test_existing_container_is_always_used(self, running: bool) -> None:
        state, _ = observe(
            previous(),
            images=[inventory()],
            containers=[{"ImageID": IMAGE, "State": "running" if running else "exited"}],
            events=[ANCHOR],
            now=NOW,
        )
        assert state.unused_since[IMAGE] is None

    def test_deleted_container_starts_observation(self) -> None:
        old = previous()
        old.unused_since[IMAGE] = None
        state, _ = observe(old, images=[inventory()], containers=[], events=[ANCHOR], now=NOW)
        assert state.unused_since[IMAGE] == NOW


@pytest.fixture
async def docker_fake(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    docker = AsyncMock(spec=DockerImages)
    docker.__aenter__.return_value = docker
    docker.__aexit__.return_value = None

    async def get(path: str) -> Any:
        return {
            "/info": {"ID": "test-engine"},
            "/images/json?all=1": [inventory()],
            "/containers/json?all=1": [],
            "/system/df": {"LayersSize": 100},
        }[path]

    docker.get.side_effect = get
    docker.events.return_value = [ANCHOR]
    docker.resolve.return_value = None
    monkeypatch.setattr(cleanup, "DockerImages", lambda: docker)
    monkeypatch.setattr(cleanup, "protected_references", AsyncMock(return_value=set()))
    monkeypatch.setattr(cleanup, "write_app_log", AsyncMock())
    return docker


async def seed(db: AsyncSession) -> PeriodicTask:
    task = PeriodicTask(
        name=cleanup.CLEANUP_TASK,
        display_name="Очистка",
        description="",
        task_path="tasks.periodic.purge_unused_docker_images",
        schedule_type=PeriodicScheduleType.INTERVAL,
        interval_seconds=86400,
    )
    db.add(task)
    db.add(DockerImageState(engine_id="test-engine", payload=previous().model_dump(mode="json")))
    await db.flush()
    return task


class TestCleanup:
    async def test_old_tagged_image_deleted(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        task = await seed(db_session)
        sizes = iter([100, 40])
        original_get = docker_fake.get.side_effect

        async def get(path: str) -> Any:
            if path == "/system/df":
                return {"LayersSize": next(sizes)}
            return await original_get(path)

        docker_fake.get.side_effect = get
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        docker_fake.remove.assert_awaited_once_with(IMAGE)
        assert result.deleted == {IMAGE: [TAG]}
        assert result.reclaimed_bytes is None
        assert result.image_layers_delta_bytes == 60
        assert task.last_result and TAG in task.last_result

    async def test_protected_reference_not_deleted(
        self, db_session: AsyncSession, docker_fake: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed(db_session)
        monkeypatch.setattr(cleanup, "protected_references", AsyncMock(return_value={TAG}))
        docker_fake.resolve.return_value = IMAGE
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert not result.deleted
        docker_fake.remove.assert_not_awaited()

    async def test_short_lived_usage_protects_image(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        await seed(db_session)
        docker_fake.events.return_value = [ANCHOR, usage_event()]
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert not result.deleted
        docker_fake.remove.assert_not_awaited()

    async def test_unknown_engine_starts_new_clock(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert result.history_reset
        docker_fake.remove.assert_not_awaited()
        assert (await db_session.get(DockerImageState, "test-engine")) is not None

    async def test_container_created_before_delete_is_kept(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        await seed(db_session)
        original_get = docker_fake.get.side_effect
        count = 0

        async def get(path: str) -> Any:
            nonlocal count
            if path == "/containers/json?all=1":
                count += 1
                return [] if count == 1 else [{"ImageID": IMAGE, "State": "exited"}]
            return await original_get(path)

        docker_fake.get.side_effect = get
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert not result.deleted
        docker_fake.remove.assert_not_awaited()

    async def test_docker_refusal_is_failure(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        task = await seed(db_session)
        response = httpx.Response(409, request=httpx.Request("DELETE", "http://docker/images/id"))
        docker_fake.remove.side_effect = httpx.HTTPStatusError(
            "conflict", request=response.request, response=response
        )
        with pytest.raises(RuntimeError, match="частичный результат"):
            await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert task.last_result and "409" in task.last_result
        assert "не удалось измерить" in task.last_result

    async def test_profile_error_prevents_any_removal(
        self, db_session: AsyncSession, docker_fake: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = await seed(db_session)
        monkeypatch.setattr(
            cleanup,
            "protected_references",
            AsyncMock(side_effect=RuntimeError("profile unavailable")),
        )
        with pytest.raises(RuntimeError, match="profile unavailable"):
            await cleanup.cleanup_docker_images(db_session, now=NOW)
        docker_fake.remove.assert_not_awaited()
        assert task.last_result and "прервана" in task.last_result

    async def test_waits_for_observer_without_skipping(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        async with async_session_factory() as other:
            await other.execute(
                sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": cleanup._IMAGE_LOCK}
            )
            operation = asyncio.create_task(cleanup.cleanup_docker_images(db_session, now=NOW))
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(operation), timeout=0.1)
                docker_fake.remove.assert_not_awaited()
            finally:
                await other.rollback()
            result = await operation
            assert result.history_reset


class TestProtection:
    async def test_required_launch_images(self, db_session: AsyncSession) -> None:
        refs = await protection.protected_references(db_session)
        assert {
            "tracker-session:latest",
            "tracker-runner-python:latest",
            "tracker-runner-bash:latest",
            "mysql:8.0",
            "postgres:16-alpine",
            "redis:7-alpine",
            "docker:27.5.1-cli",
        } <= refs


class TestDockerContract:
    async def test_no_forced_removal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.method == "DELETE":
                return httpx.Response(200, json=[{"Deleted": IMAGE}])
            return httpx.Response(200, json={"Id": IMAGE})

        async with DockerImages() as docker:
            await docker.client.aclose()
            docker.client = httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="http://docker"
            )
            await docker.remove(IMAGE)
            assert await docker.resolve(TAG) == IMAGE
        request = calls[0]
        assert request.url.params["force"] == "false"
        assert request.url.params["noprune"] == "true"
        assert IMAGE in request.url.path

    async def test_missing_reference_is_not_pulled(self) -> None:
        async with DockerImages() as docker:
            await docker.client.aclose()
            docker.client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(404)),
                base_url="http://docker",
            )
            assert await docker.resolve("missing:test") is None


class TestRetentionBoundary:
    @pytest.mark.parametrize(
        "elapsed,deleted",
        [(timedelta(days=7), True), (timedelta(days=7) - timedelta(seconds=1), False)],
    )
    async def test_full_seven_days(
        self, db_session: AsyncSession, docker_fake: AsyncMock, elapsed: timedelta, deleted: bool
    ) -> None:
        await seed(db_session)
        state = await db_session.get(DockerImageState, "test-engine")
        assert state
        history = previous()
        history.unused_since[IMAGE] = NOW - elapsed
        state.payload = history.model_dump(mode="json")
        await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert docker_fake.remove.await_count == int(deleted)

    async def test_configured_retention(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        task = await seed(db_session)
        task.image_retention_days = 14
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert not result.deleted
        docker_fake.remove.assert_not_awaited()

    async def test_repeated_cleanup(self, db_session: AsyncSession, docker_fake: AsyncMock) -> None:
        await seed(db_session)
        await cleanup.cleanup_docker_images(db_session, now=NOW)
        original_get = docker_fake.get.side_effect

        async def get(path: str) -> Any:
            if path == "/images/json?all=1":
                return []
            return await original_get(path)

        docker_fake.get.side_effect = get
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert not result.deleted
        assert docker_fake.remove.await_count == 1

    async def test_engine_failure_is_not_empty_success(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        task = await seed(db_session)
        docker_fake.get.side_effect = httpx.ConnectError("Docker unavailable")
        with pytest.raises(httpx.ConnectError):
            await cleanup.cleanup_docker_images(db_session, now=NOW)
        docker_fake.remove.assert_not_awaited()
        assert task.last_result and "прервана" in task.last_result


class TestReferenceChanges:
    def test_tagging_preserves_other_clocks(self) -> None:
        other = "sha256:" + "b" * 64
        old = previous()
        old.references = {TAG: IMAGE, "other:latest": other}
        old.unused_since[other] = NOW - timedelta(days=8)
        tag_event = {
            "Type": "image",
            "Action": "tag",
            "Actor": {"ID": other, "Attributes": {"name": "other:latest"}},
            "timeNano": 555,
        }
        state, reset = observe(
            old,
            images=[inventory(), {"Id": other, "RepoTags": ["other:latest"]}],
            containers=[],
            events=[ANCHOR, tag_event],
            now=NOW,
        )
        assert not reset
        assert state.unused_since[IMAGE] == NOW - timedelta(days=8)
        assert state.unused_since[other] == NOW

    def test_retargeting_protects_both_images(self) -> None:
        other = "sha256:" + "b" * 64
        old = previous()
        old.references = {TAG: IMAGE}
        old.unused_since[other] = NOW - timedelta(days=8)
        state, _ = observe(
            old,
            images=[{"Id": IMAGE, "RepoTags": []}, {"Id": other, "RepoTags": [TAG]}],
            containers=[],
            events=[ANCHOR, usage_event()],
            now=NOW,
        )
        assert state.unused_since == {IMAGE: NOW, other: NOW}

    def test_default_latest_alias(self) -> None:
        item = {"Id": IMAGE, "RepoTags": ["alpine:latest"]}
        state, reset = observe(
            previous(),
            images=[item],
            containers=[],
            events=[ANCHOR, usage_event("alpine")],
            now=NOW,
        )
        assert not reset
        assert state.unused_since[IMAGE] == NOW


class TestEventTransport:
    async def test_unix_timestamp_for_event_boundary(self) -> None:
        calls: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path == "/info":
                return httpx.Response(200, json={"SystemTime": "2026-12-05T12:00:00.123456789Z"})
            return httpx.Response(200, text="")

        async with DockerImages() as docker:
            await docker.client.aclose()
            docker.client = httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="http://docker"
            )
            assert await docker.events() == []
        assert calls[-1].url.params["until"] == str(int(NOW.timestamp())) + ".123457"


class TestConfiguredProtection:
    async def test_library_runner_and_session_override(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, current_user: User
    ) -> None:
        db_session.add(
            Node(
                name="custom-runner",
                created_by=current_user.id,
                node_type=NodeType.SCRIPT,
                script_language=ScriptLanguage.BASH,
                is_library_item=True,
                docker_image="custom-runner:stable",
            )
        )
        await db_session.flush()
        monkeypatch.setenv("TRACKER_SESSION_IMAGE", "custom-session:stable")
        refs = await protection.protected_references(db_session)
        assert {"custom-runner:stable", "custom-session:stable", "postgres:15-alpine"} <= refs

    async def test_session_images(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(
            Repository(
                name="go-service",
                git_url="https://git.example.com/go.git",
                test_profile={"local_runner": "session", "commands": {"unit": "go test ./..."}},
            )
        )
        await db_session.flush()
        clone = AsyncMock(side_effect=AssertionError("session must not clone"))
        render = AsyncMock(side_effect=AssertionError("session must not render Compose"))
        monkeypatch.setattr(protection, "_run_git", clone)
        monkeypatch.setattr(protection, "render_snapshot_images", render)
        monkeypatch.setenv("TRACKER_SESSION_IMAGE", "custom-session:stable")
        refs = await protection.protected_references(db_session)
        assert "custom-session:stable" in refs
        clone.assert_not_awaited()
        render.assert_not_awaited()

    async def test_active_session_snapshot_is_not_compose(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import uuid

        from db.models.test_runs import TestRun
        from tests.factories import make_task

        task = await make_task(db_session)
        repo = Repository(
            name="session-active",
            git_url="https://git.example.com/repo.git",
            test_profile={"local_runner": "session", "commands": {"unit": "true"}},
        )
        db_session.add(repo)
        await db_session.flush()
        run = TestRun(
            task_id=task.id,
            repository_id=repo.id,
            idempotency_key=uuid.uuid4(),
            check="unit",
            source="manual",
            profile=repo.test_profile,
            repository_name=repo.name,
            status="running",
        )
        db_session.add(run)
        await db_session.flush()
        directory = tmp_path / "run"
        (directory / "source").mkdir(parents=True)
        monkeypatch.setattr(protection, "run_directory", lambda *args: directory)
        render = AsyncMock(side_effect=AssertionError("session is not Compose"))
        monkeypatch.setattr(protection, "render_snapshot_images", render)
        await protection.protected_references(db_session)
        render.assert_not_awaited()

    async def test_invalid_compose(
        self,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(
            Repository(
                name="broken",
                git_url="https://git.example.com/broken.git",
                test_profile={"service": "app"},
            )
        )
        await db_session.flush()
        monkeypatch.setattr(
            protection, "_run_git", AsyncMock(side_effect=RuntimeError("invalid Compose"))
        )
        with pytest.raises(RuntimeError, match="защищённые образы профиля"):
            await protection.protected_references(db_session)

    async def test_active_profile_images(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_session.add(
            Repository(
                name="app",
                git_url="https://git.example.com/app.git",
                test_profile={"service": "app"},
            )
        )
        await db_session.flush()
        resolve = AsyncMock(return_value={"app:current", "database:current"})
        monkeypatch.setattr(protection, "profile_images", resolve)
        refs = await protection.protected_references(db_session)
        assert {"app:current", "database:current"} <= refs
        resolve.assert_awaited_once()


class TestActiveRunProtection:
    @pytest.mark.parametrize("source_kind", ["working", "snapshot", "manifest"])
    async def test_task_snapshot_and_project(
        self,
        source_kind: str,
        db_session: AsyncSession,
        current_user: User,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        profile = Profile(service="app", environment={"IMAGE": "task:current"})
        repository = Repository(
            name="app", git_url="https://git.example.com/app.git", test_profile={"service": "app"}
        )
        db_session.add(repository)
        await db_session.flush()
        task = await make_task(db_session, created_by=current_user.id)
        db_session.add(
            TaskRepository(
                task_id=task.id,
                repository_id=repository.id,
                role=RepositoryRole.READ_WRITE,
                branch_name="feature/test",
                base_branch="dev",
            )
        )
        run = TestRun(
            task_id=task.id,
            repository_id=repository.id,
            idempotency_key=uuid.uuid4(),
            check="unit",
            source="manual",
            profile={
                **profile.model_dump(),
                "memory_history": {
                    "estimates": {
                        "run": {"memory": 512 * 1024**2, "source": "history", "samples": 3}
                    }
                },
            },
            repository_name=repository.name,
        )
        db_session.add(run)
        await db_session.flush()
        source = tmp_path / task.code / repository.name
        (source / ".git").mkdir(parents=True)
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        directory = run_directory(task, run.id)
        render = AsyncMock(return_value={"app:frozen"})
        monkeypatch.setattr(protection, "render_snapshot_images", render)
        if source_kind == "manifest":
            directory.mkdir(parents=True)
            (directory / "compose.json").write_text(
                json.dumps({"services": {"app": {"image": "app:frozen"}}})
            )
        elif source_kind == "snapshot":
            (directory / "source").mkdir(parents=True)
        resolve = AsyncMock(side_effect=[{"app:base"}, {"app:task"}])
        monkeypatch.setattr(protection, "profile_images", resolve)
        refs = await protection.protected_references(db_session)
        if source_kind == "working":
            assert {"app:base", "app:task"} <= refs
            assert resolve.await_args_list[1].kwargs == {
                "profile": profile,
                "source_root": source,
                "branch": "dev",
            }
        else:
            assert {"app:base", "app:frozen"} <= refs
            assert "app:task" not in refs
            resolve.assert_awaited_once()
            if source_kind == "snapshot":
                render.assert_awaited_once_with(
                    directory / "source", profile, project=project_name(run.id)
                )
            else:
                render.assert_not_awaited()
        assert project_name(run.id) in await protection.active_run_projects(db_session)
        run.status = "success"
        await db_session.flush()
        assert project_name(run.id) not in await protection.active_run_projects(db_session)

    async def test_gitlab_run(
        self,
        db_session: AsyncSession,
        current_user: User,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repository = Repository(name="remote", git_url="https://git.example.com/remote.git")
        db_session.add(repository)
        await db_session.flush()
        task = await make_task(db_session, created_by=current_user.id)
        db_session.add(
            TestRun(
                task_id=task.id,
                repository_id=repository.id,
                idempotency_key=uuid.uuid4(),
                check="unit",
                source="agent",
                provider="gitlab",
                profile={},
                repository_name=repository.name,
            )
        )
        await db_session.flush()
        resolve = AsyncMock(side_effect=AssertionError("GitLab does not use local Compose"))
        monkeypatch.setattr(protection, "profile_images", resolve)
        await protection.protected_references(db_session)
        resolve.assert_not_awaited()

    async def test_completed_project_expires(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        await seed(db_session)
        original_get = docker_fake.get.side_effect

        async def get(path: str) -> Any:
            if path == "/images/json?all=1":
                return [
                    {
                        **inventory(),
                        "Labels": {"com.docker.compose.project": "tracker-check-finished"},
                    }
                ]
            return await original_get(path)

        docker_fake.get.side_effect = get
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert IMAGE in result.deleted


class TestPartialMeasurement:
    async def test_failed_measurement_is_unknown(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        task = await seed(db_session)
        original_get = docker_fake.get.side_effect
        count = 0

        async def get(path: str) -> Any:
            nonlocal count
            if path == "/system/df":
                count += 1
                if count > 1:
                    raise httpx.ReadError("Docker unavailable")
            return await original_get(path)

        docker_fake.get.side_effect = get
        with pytest.raises(httpx.ReadError):
            await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert task.last_result
        assert "не удалось измерить" in task.last_result
        assert TAG in task.last_result


class TestUsageBeforeRemoval:
    async def test_short_lived_usage_during_measurement(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        await seed(db_session)
        docker_fake.events.side_effect = [[ANCHOR], [ANCHOR, usage_event()]]
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert not result.deleted
        docker_fake.remove.assert_not_awaited()


class TestProfileSandbox:
    async def test_parser_is_bounded_and_isolated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def clone(*args: str, **kwargs: Any) -> tuple[int, str, str]:
            source = Path(args[-1])
            source.mkdir()
            (source / "compose.yml").write_text("services: {}")
            return 0, "", ""

        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        monkeypatch.setattr(protection, "_run_git", clone)
        monkeypatch.setattr(protection, "mapped_mount_args", AsyncMock(return_value=[]))
        run = AsyncMock(return_value='{"services":{"app":{"image":"app:current"}}}')
        monkeypatch.setattr(protection, "run_docker", run)
        repo = Repository(
            name="app",
            git_url="https://git.example.com/app.git",
            default_branch="main",
            git_credential=None,
            test_profile={"service": "app"},
        )
        assert await protection.profile_images(repo) == {"app:current"}
        assert run.await_args is not None
        args = run.await_args.args
        assert "--network=none" in args and "--pull=never" in args
        assert args[args.index("timeout") : args.index("timeout") + 5] == (
            "timeout",
            "-k",
            "10",
            "180",
            "docker",
        )
        assert "docker.sock" not in " ".join(args)
        assert not list((tmp_path / ".docker-image-cleanup").iterdir())

    async def test_cancelled_parser_is_removed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def clone(*args: str, **kwargs: Any) -> tuple[int, str, str]:
            source = Path(args[-1])
            source.mkdir()
            return 0, "", ""

        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        monkeypatch.setattr(protection, "_run_git", clone)
        monkeypatch.setattr(protection, "mapped_mount_args", AsyncMock(return_value=[]))
        run = AsyncMock(side_effect=[asyncio.CancelledError(), ""])
        monkeypatch.setattr(protection, "run_docker", run)
        repo = Repository(
            name="app",
            git_url="https://git.example.com/app.git",
            default_branch="main",
            git_credential=None,
            test_profile={"service": "app"},
        )
        with pytest.raises(asyncio.CancelledError):
            await protection.profile_images(repo)
        original_args = run.await_args_list[0].args
        name = original_args[original_args.index("--name") + 1]
        assert run.await_args_list[1].args == ("rm", "--force", name)


class TestPreciseUsage:
    def test_usage_nanoseconds_round_up(self) -> None:
        event = usage_event()
        event["timeNano"] += 789
        state, reset = observe(
            previous(), images=[inventory()], containers=[], events=[ANCHOR, event], now=NOW
        )
        assert not reset
        assert state.unused_since[IMAGE] == NOW + timedelta(microseconds=1)

    @pytest.mark.parametrize(
        "reference",
        [
            "docker.io/library/docker:27.5.1-cli",
            "index.docker.io/library/docker:27.5.1-cli",
            "registry-1.docker.io/library/docker:27.5.1-cli",
            IMAGE.removeprefix("sha256:")[:12],
        ],
    )
    def test_alias_does_not_reset_unrelated_images(self, reference: str) -> None:
        other = "sha256:" + "b" * 64
        old = previous()
        old.unused_since[other] = NOW - timedelta(days=8)
        images = [
            {"Id": IMAGE, "RepoTags": ["docker:27.5.1-cli"]},
            {"Id": other, "RepoTags": ["unrelated:old"]},
        ]
        state, reset = observe(
            old, images=images, containers=[], events=[ANCHOR, usage_event(reference)], now=NOW
        )
        assert not reset
        assert state.unused_since[IMAGE] == NOW
        assert state.unused_since[other] == NOW - timedelta(days=8)

    async def test_last_fraction_of_second_is_read(self) -> None:
        event = usage_event()
        event["timeNano"] += 500_000_000

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/info":
                return httpx.Response(200, json={"SystemTime": "2026-12-05T12:00:00.900000000Z"})
            boundary = float(request.url.params["until"])
            return httpx.Response(
                200, text=json.dumps(event) if boundary >= NOW.timestamp() + 0.5 else ""
            )

        async with DockerImages() as docker:
            await docker.client.aclose()
            docker.client = httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="http://docker"
            )
            assert await docker.events() == [event]


class TestMultipleTags:
    @pytest.mark.parametrize("retarget", [False, True])
    async def test_conflict_never_deletes_aliases(self, retarget: bool) -> None:
        refs = {"old:v1": IMAGE, "old:v2": IMAGE}
        requests: list[httpx.Request] = []
        replacement = "sha256:" + "b" * 64

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.method == "DELETE" and request.url.path == "/images/" + IMAGE:
                # Конкурентная сборка переносит тег после ответа Docker.
                if retarget:
                    refs["old:v1"] = replacement
                return httpx.Response(409)
            if request.method == "DELETE":
                refs.pop(request.url.path.removeprefix("/images/"), None)
                return httpx.Response(200)
            ref = request.url.path.removeprefix("/images/").removesuffix("/json")
            if ref == IMAGE:
                return httpx.Response(200, json={"Id": IMAGE, "RepoTags": list(refs)})
            return httpx.Response(200, json={"Id": refs[ref]})

        async with DockerImages() as docker:
            await docker.client.aclose()
            docker.client = httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="http://docker"
            )
            with pytest.raises(httpx.HTTPStatusError) as error:
                await docker.remove(IMAGE)
        assert error.value.response.status_code == 409
        assert refs == {"old:v1": replacement if retarget else IMAGE, "old:v2": IMAGE}
        assert [(request.method, request.url.path) for request in requests] == [
            ("DELETE", "/images/" + IMAGE)
        ]
        assert requests[0].url.params["force"] == "false"
        assert requests[0].url.params["noprune"] == "true"


class TestStagingRecovery:
    async def test_staging_cleanup_is_scoped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        scratch = tmp_path / ".docker-image-cleanup"
        abandoned = scratch / "profile-abandoned" / "source"
        abandoned.mkdir(parents=True)
        (abandoned / "private-code").write_text("code")
        task = tmp_path / "RR-1"
        task.mkdir()
        (task / "access_task.txt").write_text("keep")
        link = scratch / "profile-link"
        link.symlink_to(task, target_is_directory=True)
        await protection.purge_profile_staging()
        assert not list(scratch.iterdir())
        assert (task / "access_task.txt").read_text() == "keep"

    async def test_symlink_root_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        actual = tmp_path / "task"
        actual.mkdir()
        (actual / "tmp-data").mkdir()
        (tmp_path / ".docker-image-cleanup").symlink_to(actual, target_is_directory=True)
        with pytest.raises(RuntimeError, match="символической ссылкой"):
            await protection.purge_profile_staging()
        assert (actual / "tmp-data").exists()


class TestFrozenSnapshot:
    async def test_environment_is_not_rewritten(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRACKER_REPOS_ROOT", str(tmp_path))
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        (snapshot / ".env").write_text("IMAGE=app:old\n")
        (snapshot / "compose.yml").write_text("services: {}")
        mount = AsyncMock(return_value=[])
        monkeypatch.setattr(protection, "mapped_mount_args", mount)
        run = AsyncMock(return_value='{"services":{"app":{"image":"app:old"}}}')
        monkeypatch.setattr(protection, "run_docker", run)
        refs = await protection.render_snapshot_images(
            snapshot,
            Profile(service="app", environment={"IMAGE": "app:new"}),
            project="tracker-check-frozen",
        )
        assert refs == {"app:old"}
        assert (snapshot / ".env").read_text() == "IMAGE=app:old\n"
        assert mount.await_args and mount.await_args.kwargs["readonly"]
        assert run.await_args
        args = run.await_args.args
        assert args[args.index("--project-name") + 1] == "tracker-check-frozen"


class TestJobOwnership:
    async def test_duplicate_preserves_run_state(
        self, run_migrations: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = PeriodicTask(
            id=uuid.uuid4(),
            name=cleanup.CLEANUP_TASK,
            display_name="Очистка",
            description="",
            task_path="tasks.periodic.purge_unused_docker_images",
            schedule_type=PeriodicScheduleType.INTERVAL,
            interval_seconds=86400,
            last_run_status=PeriodicRunStatus.RUNNING,
            last_result="Предыдущий результат",
            next_run_at=NOW,
        )
        async with async_session_factory() as db:
            db.add(task)
            await db.commit()
        execute = AsyncMock()
        monkeypatch.setattr(periodic, "_run_periodic_async", execute)
        try:
            async with engine.begin() as owner:
                await owner.execute(
                    sa.text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": periodic.IMAGE_CLEANUP_RUN_LOCK},
                )
                await periodic._run_image_cleanup()
                execute.assert_not_awaited()
                async with async_session_factory() as db:
                    stored = await db.get(PeriodicTask, task.id)
                    assert stored and stored.last_run_status is PeriodicRunStatus.RUNNING
                    assert stored.last_result == "Предыдущий результат"
                    assert stored.next_run_at == NOW
            await periodic._run_image_cleanup()
            execute.assert_awaited_once()
        finally:
            async with async_session_factory() as db:
                await db.execute(sa.delete(PeriodicTask).where(PeriodicTask.id == task.id))
                await db.commit()


class TestHonestDiskMeasurement:
    async def test_growth_is_not_reclaimed_space(
        self, db_session: AsyncSession, docker_fake: AsyncMock
    ) -> None:
        await seed(db_session)
        sizes = iter([100, 200])
        original_get = docker_fake.get.side_effect

        async def get(path: str) -> Any:
            if path == "/system/df":
                return {"LayersSize": next(sizes)}
            return await original_get(path)

        docker_fake.get.side_effect = get
        result = await cleanup.cleanup_docker_images(db_session, now=NOW)
        assert IMAGE in result.deleted
        assert result.reclaimed_bytes is None
        assert result.image_layers_delta_bytes == -100
        assert "не освобождение диска" in result.summary()
