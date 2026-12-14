"""
Секреты не ломают протокол pytest и не попадают в сохраняемую диагностику.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from db.models.test_runs import TestRun as Run
from services import test_runs
from services.ci_log_files import LogWriter, redact
from services.test_pytest_diagnostics import FailureStream
from services.test_run_metrics import TestRunMonitor as Monitor
from services.tracker_pytest_reporter import PREFIX


@pytest.fixture
def diagnostic_environment() -> dict[str, str]:
    return {
        "MARKER_SECRET": "TEST",
        "KEY_SECRET": "nodeid",
        "STAGE_KEY_SECRET": "when",
        "STAGE_SECRET": "call",
        "TRACE_KEY_SECRET": "traceback",
        "VALUE_SECRET": 'токен"\\пароль',
    }


@pytest.fixture
def failure_record(diagnostic_environment: dict[str, str]) -> dict[str, str]:
    return {
        "nodeid": "tests/test_nodeid.py::test_when",
        "when": "call",
        "traceback": "assert False: " + " ".join(diagnostic_environment.values()),
    }


class TestFailureProtocol:
    @pytest.mark.parametrize("chunk_size", [1, 17, 100000])
    @pytest.mark.parametrize("ascii_only", [False, True])
    def test_protocol_before_redaction(
        self,
        diagnostic_environment: dict[str, str],
        failure_record: dict[str, str],
        chunk_size: int,
        ascii_only: bool,
    ) -> None:
        stream = FailureStream(redact=lambda text: redact(text, diagnostic_environment))
        text = PREFIX + json.dumps(failure_record, ensure_ascii=ascii_only) + "\n"
        for offset in range(0, len(text), chunk_size):
            stream.feed(text[offset : offset + chunk_size])
        assert stream.count == 1
        assert stream.failures == [
            {
                "nodeid": redact(failure_record["nodeid"], diagnostic_environment),
                "when": "call",
                "traceback": redact(failure_record["traceback"], diagnostic_environment),
            }
        ]
        assert not stream.buffer

    def test_redaction_before_truncation(self) -> None:
        secret = "sensitive-value-across-limit"
        record = {"nodeid": "x" * 995 + secret, "when": "setup", "traceback": "y" * 5995 + secret}
        stream = FailureStream(redact=lambda text: redact(text, {"SECRET": secret}))
        stream.feed(PREFIX + json.dumps(record) + "\n")
        assert stream.count == 1
        assert stream.failures[0] == {
            "nodeid": "x" * 995 + "***",
            "when": "setup",
            "traceback": "y" * 5995 + "***",
        }

    def test_invalid_stage(self, failure_record: dict[str, str]) -> None:
        stream = FailureStream(redact=lambda _text: "call")
        stream.feed(PREFIX + json.dumps({**failure_record, "when": "invalid"}) + "\n")
        assert stream.count == 0 and not stream.failures


class TestExecutorDiagnostics:
    @pytest.mark.parametrize("archive", [False, True])
    async def test_sanitized_diagnostics(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        diagnostic_environment: dict[str, str],
        failure_record: dict[str, str],
        archive: bool,
    ) -> None:
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path / "artifacts"))
        update = AsyncMock()
        monkeypatch.setattr(test_runs, "update_run", update)
        monkeypatch.setattr(test_runs, "cancelled", AsyncMock(return_value=False))
        run = Run(
            id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            logs="",
            profile={"environment": diagnostic_environment},
        )
        executor = test_runs.ComposeExecutor(run, tmp_path, task_code="CI-1" if archive else None)
        monitor = Monitor(run.id, AsyncMock(), lambda text: redact(text, diagnostic_environment))
        executor.resource_monitor = monitor
        data = (PREFIX + json.dumps(failure_record, ensure_ascii=False) + "\n").encode()
        # Декодер должен собрать Unicode, разделённый между чтениями stdout.
        split = data.index("т".encode()) + 1
        program = (
            "import os, time\n"
            f"os.write(1, {data[:split]!r})\n"
            "time.sleep(0.05)\n"
            f"os.write(1, {data[split:]!r})\n"
            "raise SystemExit(1)\n"
        )
        with pytest.raises(test_runs.ComposeFailed) as failure:
            await executor.command([sys.executable, "-c", program])
        assert failure.value.exit_code == 1
        assert executor.pytest_failures.count == monitor.snapshot.pytest_failure_count == 1
        expected = {
            "nodeid": redact(failure_record["nodeid"], diagnostic_environment),
            "when": "call",
            "traceback": redact(failure_record["traceback"], diagnostic_environment),
        }
        assert monitor.snapshot.pytest_failures == [expected]
        saved = [
            call.kwargs["resource_usage"]
            for call in update.await_args_list
            if "resource_usage" in call.kwargs
        ]
        assert saved and all(item["pytest_failures"] == [expected] for item in saved)
        texts = [executor.logs, str(failure.value)]
        texts += [call.kwargs["logs"] for call in update.await_args_list if "logs" in call.kwargs]
        if archive:
            texts.append((tmp_path / "artifacts/CI-1/test-logs" / f"{run.id}.log").read_text())
        assert all(value not in text for text in texts for value in diagnostic_environment.values())


class TestSecretRedaction:
    @pytest.mark.parametrize("ellipsis", ["...", "…"])
    @pytest.mark.parametrize("prefix_length", [4, 8, 15])
    @pytest.mark.parametrize("chunk_size", [1, 7, 100000])
    def test_truncated_secret(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        ellipsis: str,
        prefix_length: int,
        chunk_size: int,
    ) -> None:
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
        secret = "private-token-value-with-suffix"
        prefix = secret[:prefix_length]
        text = f"FAILED test_example.py - AssertionError: {prefix}{ellipsis}\n"
        assert redact(text, {"SECRET": secret}) == text.replace(prefix, "***")
        identity = uuid.uuid4()
        writer = LogWriter("CI-1", identity, {"SECRET": secret})
        safe = ""
        try:
            for offset in range(0, len(text), chunk_size):
                safe += writer.write(text[offset : offset + chunk_size])
                assert len(writer.pending) <= writer.hold
            safe += writer.write("", final=True)
        finally:
            writer.close()
        assert safe == text.replace(prefix, "***")
        assert (tmp_path / "CI-1/test-logs" / f"{identity}.log").read_text() == safe

    def test_unrelated_text(
        self,
    ) -> None:
        text = "private-pipeline... and pri... followed by normal traceback..."
        assert redact(text, {"SECRET": "private-token-value"}) == text

    @pytest.mark.parametrize("secret", ["aaaaabaaaaab", "abababababab", 'секрет"\\значение'])
    @pytest.mark.parametrize("chunk_size", [1, 7, 100000])
    def test_full_and_truncated_secret(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        secret: str,
        chunk_size: int,
    ) -> None:
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
        text = f"{secret}... and {secret[:-1]}...\n"
        expected = "***... and ***...\n"
        assert redact(text, {"SECRET": secret}) == expected
        writer = LogWriter("CI-1", uuid.uuid4(), {"SECRET": secret})
        safe = ""
        try:
            for start in range(0, len(text), chunk_size):
                safe += writer.write(text[start : start + chunk_size])
            safe += writer.write("", final=True)
        finally:
            writer.close()
        assert safe == expected

    @pytest.mark.parametrize("chunk_size", [1, 4, 7, 100000])
    @pytest.mark.parametrize("suffix", ["", "...", "…"])
    def test_secret_prefix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk_size: int, suffix: str
    ) -> None:
        monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
        environment = {"SHORT": "abcd", "LONG": "abcdEFGHIJK"}
        text = f"start abcdEFGHIJK{suffix} and abcd end\n" * 10
        expected = f"start ***{suffix} and *** end\n" * 10
        identity = uuid.uuid4()
        writer = LogWriter("CI-1", identity, environment)
        safe = ""
        try:
            for start in range(0, len(text), chunk_size):
                safe += writer.write(text[start : start + chunk_size])
                assert len(writer.pending) <= writer.hold
            safe += writer.write("", final=True)
        finally:
            writer.close()
        assert safe == expected
        assert (tmp_path / "CI-1/test-logs" / f"{identity}.log").read_text() == expected
