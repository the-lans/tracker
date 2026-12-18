"""
Большие журналы читаются страницами из завершённого защищённого архива.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from services import gitlab_test_logs
from services.errors import ExternalServiceError, ValidationError
from services.gitlab_test_logs import open_remote_log, remote_log_page
from services.gitlab_test_runs import poll_remote
from services.task_artifacts import task_artifacts_dir
from tests.gitlab_test_support import create_remote_run


@pytest.fixture
async def completed_log(gitlab_environment: Any) -> Any:
    env = gitlab_environment
    run = await create_remote_run(env)
    await poll_remote(run.id)
    await env.db.refresh(run)
    env.run = run
    return env


class TestLogPages:
    async def test_large_logs_are_cached(self, completed_log: Any) -> None:
        env = completed_log
        env.client.test_trace = AsyncMock(return_value=b"x" * (1100 * 1024))
        page = await remote_log_page(env.db, env.run, offset="0", limit="8192", version="")
        assert page["total_bytes"] > 2 * 1024 * 1024
        assert not page["eof"] and len(page["logs"].encode()) <= 8192
        for _ in range(3):
            page = await remote_log_page(
                env.db,
                env.run,
                offset=str(page["next_offset"]),
                limit="8192",
                version=page["version"],
            )
        assert env.client.test_trace.await_count == 2
        assert not env.db.in_transaction()

    @pytest.mark.parametrize(
        "error", [ExternalServiceError("temporary", is_transient=True), asyncio.CancelledError()]
    )
    async def test_partial_download_is_not_cached(
        self, completed_log: Any, error: BaseException
    ) -> None:
        env = completed_log
        original = env.client.iter_test_trace

        async def broken(*args: Any) -> AsyncIterator[bytes]:
            yield b"partial output"
            raise error

        env.client.iter_test_trace = broken
        with pytest.raises(type(error)):
            await remote_log_page(env.db, env.run, offset="0", limit="8192", version="")
        assert not list((task_artifacts_dir(env.task.code) / "test-logs").glob("*.log"))
        env.client.iter_test_trace = original
        env.client.test_trace = AsyncMock(return_value=b"completed output")
        page = await remote_log_page(env.db, env.run, offset="0", limit="8192", version="")
        assert "completed output" in page["logs"] and "partial output" not in page["logs"]

    async def test_archive_limit_discards_partial_file(
        self, completed_log: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = completed_log
        monkeypatch.setattr(gitlab_test_logs, "MAX_ARCHIVE_BYTES", 1024)
        env.client.test_trace = AsyncMock(return_value=b"x" * 2048)
        with pytest.raises(ValidationError, match="предел архива"):
            await remote_log_page(env.db, env.run, offset="0", limit="8192", version="")
        assert not list((task_artifacts_dir(env.task.code) / "test-logs").glob("*.log"))


class TestLogDownload:
    async def test_download_over_two_megabytes(
        self, completed_log: Any, authed_client: Any
    ) -> None:
        env = completed_log
        content = b"x" * (3 * 1024 * 1024)
        env.client.test_trace = AsyncMock(return_value=content)
        path = f"/tasks/{env.task.id}/test-runs/{env.run.id}/gitlab/jobs/1/log"
        first = await authed_client.get(path)
        second = await authed_client.get(path)
        assert first.status_code == second.status_code == 200
        assert first.content == second.content == content
        assert env.client.test_trace.await_count == 1

    async def test_masks_secrets_and_keeps_utf8(self, completed_log: Any) -> None:
        env = completed_log
        env.run.profile = {**env.run.profile, "environment": {"TOKEN": "private-secret"}}
        await env.db.commit()
        env.client.log_environment = lambda values: {**values, "API": "api-secret"}
        content = b"a" * 65530 + b"api-secret private-secret"
        content += b"a" * (2 * 65536 - 2 - len(content)) + "🔥".encode()
        env.client.test_trace = AsyncMock(return_value=content)
        with await open_remote_log(env.db, env.run, 1) as file:
            actual = file.read().decode()
        assert actual == content.decode().replace("api-secret", "***").replace(
            "private-secret", "***"
        )


class TestLogValidation:
    @pytest.mark.parametrize("offset,limit", [("-1", "8192"), ("bad", "8192"), ("0", "8193")])
    async def test_invalid_page_does_not_download(
        self, completed_log: Any, offset: str, limit: str
    ) -> None:
        env = completed_log
        with pytest.raises(ValidationError):
            await remote_log_page(env.db, env.run, offset=offset, limit=limit, version="")
        env.client.test_trace.assert_not_awaited()


class TestLogSchema:
    async def test_plain_text_download(self, authed_client: Any) -> None:
        result = await authed_client.get("/openapi.json")
        schema = result.json()
        path = "/tasks/{task_id}/test-runs/{run_id}/gitlab/jobs/{job_id}/log"
        content = schema["paths"][path]["get"]["responses"]["200"]["content"]
        assert set(content) == {"text/plain"}


class TestLiveLogSnapshot:
    async def test_refresh_replaces_live_snapshot(self, completed_log: Any) -> None:
        env = completed_log
        remote = dict(env.run.remote)
        remote["jobs"] = [{**job, "status": "running"} for job in remote["jobs"]]
        env.run.remote = remote
        await env.db.commit()
        env.client.test_trace = AsyncMock(return_value=b"first")
        first = await remote_log_page(env.db, env.run, offset="0", limit="8192", version="")
        assert not first["log_complete"]
        env.client.test_trace.return_value = b"second"
        same = await remote_log_page(
            env.db, env.run, offset="0", limit="8192", version=first["version"]
        )
        assert same["logs"] == first["logs"] and env.client.test_trace.await_count == 2
        updated = await remote_log_page(env.db, env.run, offset="0", limit="8192", version="")
        assert "second" in updated["logs"] and env.client.test_trace.await_count == 4
        assert len(list((task_artifacts_dir(env.task.code) / "test-logs").glob("*.log"))) == 1
