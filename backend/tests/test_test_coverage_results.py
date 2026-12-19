"""Результат тестов и порог покрытия — независимые факты."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from services.test_pytest_diagnostics import FailureStream, reporter_command
from services.test_run_results import ExecutionResult, PytestSummary
from services.tracker_pytest_reporter import START_PREFIX, SUMMARY_PREFIX, finalize_ci_contract


@pytest.fixture
def summary_record() -> str:
    return (
        SUMMARY_PREFIX
        + json.dumps({"passed": 24, "failed": 0, "errors": 0, "coverage_failed": True})
        + "\n"
    )


class TestSummaryStream:
    @pytest.mark.parametrize("chunk_size", [1, 17, 100000])
    def test_chunks(self, summary_record: str, chunk_size: int) -> None:
        stream = FailureStream()
        text = START_PREFIX + "{}\n" + summary_record
        for offset in range(0, len(text), chunk_size):
            stream.feed(text[offset : offset + chunk_size])
        summary = stream.completed_summary
        assert summary is not None and summary.tests_passed and summary.coverage_failed
        assert stream.count == 0

    @pytest.mark.parametrize("record", ["{}", "null", "[]", '{"passed": -1}', "invalid"])
    def test_invalid_summary(self, record: str) -> None:
        stream = FailureStream()
        stream.feed(START_PREFIX + "{}\n" + SUMMARY_PREFIX + record + "\n")
        assert stream.completed_summary is None

    def test_incomplete_session(self, summary_record: str) -> None:
        stream = FailureStream()
        stream.feed(START_PREFIX + "{}\n" + summary_record + START_PREFIX + "{}\n")
        assert stream.completed_summary is None

    def test_multiple_sessions(self, summary_record: str) -> None:
        stream = FailureStream()
        stream.feed(START_PREFIX + "{}\n" + summary_record)
        failed = (
            SUMMARY_PREFIX
            + json.dumps({"passed": 0, "failed": 1, "errors": 0, "coverage_failed": False})
            + "\n"
        )
        stream.feed(START_PREFIX + "{}\n" + failed)
        assert stream.completed_summary is not None
        assert not stream.completed_summary.tests_passed

    def test_legacy_result(self) -> None:
        result = ExecutionResult.model_validate(
            {
                "attempt_started_at": "2026-12-17T12:00:00Z",
                "completed_at": "2026-12-17T12:01:00Z",
                "status": "failed",
                "exit_code": 1,
                "command_started": True,
            }
        )
        assert result.pytest_summary is None


class TestActualPytest:
    @pytest.mark.parametrize(
        ("scenario", "coverage", "exit_code", "tests_passed", "coverage_failed"),
        [
            ("pass", True, 0, True, True),
            ("other_command", True, 1, True, True),
            ("fail", True, 1, False, True),
            ("pass", False, 0, True, False),
            ("collection", True, 2, False, False),
        ],
    )
    def test_outcome(
        self,
        *,
        tmp_path: Path,
        scenario: str,
        coverage: bool,
        exit_code: int,
        tests_passed: bool,
        coverage_failed: bool,
    ) -> None:
        (tmp_path / "probe.py").write_text(
            "def used():\n    return 1\ndef unused():\n    return 2\n"
        )
        source = "import probe\ndef test_probe():\n    assert probe.used() == 1\n"
        if scenario == "fail":
            source = source.replace("== 1", "== 2")
        elif scenario == "collection":
            source = "raise RuntimeError('collection failed')\n"
        (tmp_path / "test_probe.py").write_text(source)
        plugin_root = Path(__file__).resolve().parents[1] / "services"
        environment = {
            **os.environ,
            "PYTHONPATH": str(plugin_root),
            "PYTEST_PLUGINS": "tracker_pytest_reporter",
            "PYTEST_ADDOPTS": "",
            "COVERAGE_FILE": str(tmp_path / ".coverage"),
            "TRACKER_PYTEST_RESULT_DIR": str(tmp_path / ".tracker-pytest-results"),
        }
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        if coverage:
            command.extend(["--cov=probe", "--cov-fail-under=100", "--cov-report=term"])
        if scenario == "other_command":
            command = ["sh", "-c", shlex.join(command) + "; exit 1"]
        result = subprocess.run(
            command,
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == exit_code, result.stdout + result.stderr

        finalize_ci_contract(tmp_path, "v2", "success" if result.returncode == 0 else "failed")
        artifact = tmp_path / "tracker-test-result.json"
        assert artifact.exists() is (coverage and scenario == "pass")

        stream = FailureStream()
        stream.feed(result.stdout + "\n" + result.stderr)
        # При реальном падении поток сохраняет traceback и не подтверждает успех.
        summary = stream.summary
        assert isinstance(summary, PytestSummary)
        assert summary.tests_passed is tests_passed
        assert summary.coverage_failed is coverage_failed
        assert (
            stream.completed_summary is None
            if scenario == "fail"
            else stream.completed_summary is not None
        )


class TestReporterCommand:
    @pytest.mark.parametrize("command,exit_code", [("printf done", 0), ("exit 7", 7)])
    def test_non_pytest_command(self, command: str, exit_code: int, tmp_path: Path) -> None:
        result = subprocess.run(
            ["sh", "-c", reporter_command(command)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == exit_code
        assert SUMMARY_PREFIX not in result.stdout + result.stderr


class TestCiContract:
    @pytest.mark.parametrize("job_status", ["success", "failed", "canceled"])
    def test_job_status(self, tmp_path: Path, job_status: str) -> None:
        records = tmp_path / ".tracker-pytest-results"
        records.mkdir()
        (records / "one.json").write_text(
            json.dumps(
                {
                    "completed": True,
                    "passed": 4,
                    "failed": 0,
                    "errors": 0,
                    "coverage_failed": True,
                }
            )
        )
        finalize_ci_contract(tmp_path, "v2", job_status)
        assert (tmp_path / "tracker-test-result.json").exists() == (job_status == "success")
        assert (
            json.loads((tmp_path / "tracker-test-contract.json").read_text())[
                "configuration_version"
            ]
            == "v2"
        )

    def test_interrupted_session(self, tmp_path: Path) -> None:
        records = tmp_path / ".tracker-pytest-results"
        records.mkdir()
        (records / "one.json").write_text(
            json.dumps(
                {
                    "completed": True,
                    "passed": 4,
                    "failed": 0,
                    "errors": 0,
                    "coverage_failed": True,
                }
            )
        )
        (records / "two.json").write_text('{"completed": false}')
        finalize_ci_contract(tmp_path, "v2", "success")
        assert not (tmp_path / "tracker-test-result.json").exists()
