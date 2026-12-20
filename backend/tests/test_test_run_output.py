"""
Размер MCP, UTF-8, секреты и безопасное дочитывание сохранённого лога.
"""

import json
import uuid

import pytest

from db.models.test_runs import TestRun
from services.errors import ValidationError
from services.test_agent import response
from services.test_run_output import MCP_RESPONSE_BYTES, RESULT_JSON_BYTES, compact_result, log_page


def make_run(logs: str) -> TestRun:
    return TestRun(
        id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        repository_name="repo",
        check="unit",
        status="failed",
        cleanup_status="done",
        profile={"commands": {"unit": "pytest"}, "environment": {"TOKEN": "private-value"}},
        logs=logs,
        exit_code=1,
        summary=None,
        error="Проверки не прошли",
    )


class TestRunOutput:
    @pytest.mark.parametrize(
        "provider,image,source,equivalence",
        [
            ("tracker", "tracker-session:recorded", "tracker_image", "not_verified"),
            ("tracker", None, "repository_compose", "not_verified"),
            ("gitlab", None, "gitlab_ci", "native"),
        ],
    )
    def test_execution_environment(
        self, provider: str, image: str | None, source: str, equivalence: str
    ) -> None:
        run = make_run("failed check")
        run.provider = provider
        run.profile = {**run.profile, "runner_image": image}
        payload = compact_result(run)
        assert payload["environment_source"] == source
        assert payload["ci_equivalence"] == equivalence
        assert payload["status"] == "failed"

    @pytest.mark.parametrize("text", ["Ошибка 🔥\n" * 200_000, '\x00"\\\n' * 300_000])
    def test_large_result(self, text: str) -> None:
        run = make_run(text + "FAILED test_auth\nprivate-value")
        payload = compact_result(run)
        envelope = response(payload)
        assert len(json.dumps(envelope).encode()) < 512 * 1024
        assert len(envelope["content"][0]["text"].encode()) <= MCP_RESPONSE_BYTES
        assert payload["status"] == "failed" and payload["exit_code"] == 1
        assert payload["logs_truncated"]
        assert "private-value" not in json.dumps(envelope)
        assert run.logs == text + "FAILED test_auth\nprivate-value"

    def test_utf8_pages(self) -> None:
        text = "Ошибка🔥\n" * 2000
        run = make_run(text)
        parts = []
        offset, version = "0", ""
        while True:
            page = log_page(run, offset=offset, limit="101", version=version)
            parts.append(page["logs"])
            if page["eof"]:
                break
            offset, version = str(page["next_offset"]), page["version"]
        assert "".join(parts) == text
        run.logs += "changed"
        with pytest.raises(ValidationError, match="изменился"):
            log_page(run, offset=offset, limit="101", version=version)

    @pytest.mark.parametrize(
        ("offset", "limit"), [("-1", "10"), ("0", "99999"), ("a", "10"), ("1", "10"), ("0", "1")]
    )
    def test_invalid_page(self, offset: str, limit: str) -> None:
        with pytest.raises(ValidationError):
            log_page(make_run("Ошибка"), offset=offset, limit=limit, version="")

    def test_response_limit(self) -> None:
        result = response({"huge": "x" * 2_000_000})
        assert result["is_error"]
        assert len(result["content"][0]["text"].encode()) < MCP_RESPONSE_BYTES

    def test_pair_limit(self) -> None:
        run = make_run('\x00\\"' * 400_000)
        run.summary = "\x00" * 20_000
        run.error = "\x00" * 20_000
        run.report_files = ["\x00" * 2000] * 100
        payload = compact_result(run)
        envelope = response([payload, payload])
        assert not envelope["is_error"]
        assert len(envelope["content"][0]["text"].encode()) <= MCP_RESPONSE_BYTES
        assert payload["status"] == "failed"


class TestRemoteResultSize:
    @pytest.mark.parametrize("job_count", [0, 100, 500])
    @pytest.mark.parametrize("text", ["Ошибка 🔥", '\x00"\\'])
    def test_large_remote_result_preserves_status(self, job_count: int, text: str) -> None:
        run = make_run(text * 10000)
        run.remote = {
            "pipeline_id": 42,
            "web_url": "https://gitlab.example/42",
            "sha": "a" * 40,
            "ref": text * 200,
            "state": "running",
            "jobs": [{"id": i, "name": text * 200, "status": "running"} for i in range(job_count)],
            "preparation_jobs": [{"id": 501, "status": "success"}],
            "report": {
                "total_count": 10,
                "success_count": 0,
                "failed_count": 10,
                "failures": [{"name": text * 100, "system_output": text * 2000}] * 10,
            },
        }
        original = json.dumps(run.remote)
        payload = compact_result(run)
        assert len(json.dumps(payload, ensure_ascii=False).encode()) <= RESULT_JSON_BYTES
        envelope = response([payload, payload])
        assert not envelope["is_error"]
        assert payload["status"] == "failed" and payload["remote"]["pipeline_id"] == 42
        assert payload["remote"]["job_count"] == job_count
        assert payload["remote"]["running_jobs"] == job_count
        assert payload["remote"]["report"]["failed_count"] == 10
        assert "jobs" not in payload["remote"]
        assert "failures" not in payload["remote"]["report"]
        assert json.dumps(run.remote) == original
