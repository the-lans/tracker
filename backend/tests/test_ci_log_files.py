"""
Полный журнал, границы секретов, чтение порциями и запрет символьных ссылок.
"""

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from db.models.tasks import Task
from db.models.test_runs import TestRun
from services import test_runs
from services.ci_log_files import LogWriter, log_relative, open_log
from services.errors import ValidationError
from services.task_artifacts import task_artifacts_dir
from services.test_run_output import log_page


class TestLogFiles:
    @pytest.mark.parametrize(
        "chunks",
        [
            ["start private-", "value end"],
            ["start ", "private-value", " end"],
            ["start private-value end"],
        ],
    )
    def test_secret_boundaries(self, chunks: list[str]) -> None:
        identifier = uuid.uuid4()
        writer = LogWriter("CI-1", identifier, {"TOKEN": "private-value"})
        for chunk in chunks:
            writer.write(chunk)
        writer.close()
        with open_log("CI-1", identifier) as file:
            assert file.read().decode() == "start *** end"

    def test_overlapping_secrets(self) -> None:
        identifier = uuid.uuid4()
        writer = LogWriter("CI-1", identifier, {"A": "abcdefgh", "B": "fghijkl"})
        writer.write("abcdefghijkl" * 2)
        writer.close()
        with open_log("CI-1", identifier) as file:
            assert "abcdefgh" not in file.read().decode()

    @pytest.mark.parametrize("link_folder", [False, True])
    def test_rejects_symlinks(
        self, user_files_root: Path, tmp_path: Path, link_folder: bool
    ) -> None:
        identifier = uuid.uuid4()
        directory = user_files_root / "CI-1"
        directory.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        if link_folder:
            (directory / "test-logs").symlink_to(outside, target_is_directory=True)
        else:
            (directory / "test-logs").mkdir()
            (directory / "test-logs" / f"{identifier}.log").symlink_to(outside / "private")
        with pytest.raises(OSError):
            open_log("CI-1", identifier, write=True)
        assert list(outside.iterdir()) == []

    @pytest.mark.parametrize("write", [False, True])
    @pytest.mark.parametrize("kind", ["fifo", "directory"])
    def test_rejects_special_files(
        self,
        user_files_root: Path,
        write: bool,
        kind: str,
    ) -> None:
        identifier = uuid.uuid4()
        folder = user_files_root / "CI-1" / "test-logs"
        folder.mkdir(parents=True)
        target = folder / f"{identifier}.log"
        if kind == "fifo":
            os.mkfifo(target)
        else:
            target.mkdir()
        # Подпроцесс гарантирует, что регрессия не повесит сам pytest.
        script = (
            "import uuid\nfrom services.ci_log_files import open_log\n"
            "try:\n"
            f"    file = open_log('CI-1', uuid.UUID('{identifier}'), write={write})\n"
            "except OSError:\n    pass\n"
            "else:\n    file.close()\n"
            "    raise SystemExit('Ожидался отказ для специального файла')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            timeout=3,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize("secret", ["aaaa", "abab", "абаб", "a.*a"])
    @pytest.mark.parametrize("chunk_size", [3, 8192])
    def test_repeating_secret_stays_bounded(self, secret: str, chunk_size: int) -> None:
        identifier = uuid.uuid4()
        text = secret * 4096
        writer = LogWriter("CI-1", identifier, {"PASSWORD": secret})
        for start in range(0, len(text), chunk_size):
            writer.write(text[start : start + chunk_size])
            assert len(writer.pending) <= writer.hold
        assert writer.file.tell() > 0
        writer.close()
        with open_log("CI-1", identifier) as file:
            assert file.read().decode() == "***" * 4096

    @pytest.mark.parametrize(
        "chunks",
        [
            ["abcdefghijkl"],
            ["abcd", "efgh", "ijkl"],
            list("abcdefghijkl"),
        ],
    )
    def test_overlapping_secret_stream(self, chunks: list[str]) -> None:
        identifier = uuid.uuid4()
        writer = LogWriter("CI-1", identifier, {"A": "abcdefgh", "B": "fghijkl"})
        for chunk in chunks:
            writer.write(chunk)
            assert len(writer.pending) <= writer.hold
        writer.close()
        with open_log("CI-1", identifier) as file:
            assert file.read().decode() == "***ijkl"

    async def test_full_log_survives_db_tail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        run = TestRun(id=uuid.uuid4(), task_id=uuid.uuid4(), profile={}, logs="")

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if "logs" in values:
                run.logs = values["logs"]

        monkeypatch.setattr(test_runs, "update_run", update)
        monkeypatch.setattr(test_runs, "cancelled", AsyncMock(return_value=False))
        executor = test_runs.ComposeExecutor(run, tmp_path, task_code="CI-1")
        await executor.command(
            [sys.executable, "-c", "import sys; sys.stdout.write('EARLY_ERROR\\n'+'x'*1100000)"]
        )
        assert "EARLY_ERROR" not in run.logs
        run.log_artifact = executor.log_artifact
        assert run.log_artifact == log_relative(run.id)
        page = log_page(run, offset="0", limit="8192", version="", task_code="CI-1")
        assert page["logs"].startswith("EARLY_ERROR")
        assert page["total_bytes"] > 1_100_000
        assert page["log_complete"]
        assert len(json.dumps(page).encode()) < 64 * 1024

    def test_archive_pages_and_missing_file(self) -> None:
        run = TestRun(id=uuid.uuid4(), profile={}, logs="tail")
        run.log_artifact = log_relative(run.id)
        text = "Ошибка🔥\n" * 20
        writer = LogWriter("CI-1", run.id, {})
        writer.write(text)
        writer.close()
        offset, version, parts = "0", "", []
        while True:
            page = log_page(run, offset=offset, limit="31", version=version, task_code="CI-1")
            parts.append(page["logs"])
            if page["eof"]:
                break
            offset, version = str(page["next_offset"]), page["version"]
        assert "".join(parts) == text
        with open_log("CI-1", run.id, write=True) as file:
            file.write(b"changed")
        with pytest.raises(ValidationError, match="изменился"):
            log_page(run, offset="0", limit="31", version=version, task_code="CI-1")
        with pytest.raises(ValidationError, match="недоступен"):
            log_page(run, offset="0", limit="31", version="", task_code="CI-2")


class TestCaptureFailures:
    async def test_partial_log_is_not_full(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        run = TestRun(id=uuid.uuid4(), task_id=uuid.uuid4(), profile={}, logs="")

        async def update(run_id: uuid.UUID, **values: Any) -> None:
            if "logs" in values:
                raise RuntimeError("DB unavailable")

        monkeypatch.setattr(test_runs, "update_run", update)
        monkeypatch.setattr(test_runs, "cancelled", AsyncMock(return_value=False))
        executor = test_runs.ComposeExecutor(run, tmp_path, task_code="CI-1")
        with pytest.raises(RuntimeError, match="DB unavailable"):
            await asyncio.wait_for(
                executor.command(
                    [
                        sys.executable,
                        "-c",
                        "import sys; sys.stdout.write('x'*1100000)",
                    ]
                ),
                3,
            )
        assert executor.log_artifact is None


class TestAttemptArtifacts:
    def test_separate_attempt_logs(
        self,
    ) -> None:
        identifier = uuid.uuid4()
        for number, content in ((1, "first"), (2, "second")):
            writer = LogWriter("CI-attempts", identifier, {}, attempt=number)
            writer.write(content)
            writer.close()
        with open_log("CI-attempts", identifier) as first:
            assert first.read() == b"first"
        with open_log("CI-attempts", identifier, attempt=2) as second:
            assert second.read() == b"second"
        assert log_relative(identifier) != log_relative(identifier, 2)

    async def test_separate_attempt_reports(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run = TestRun(id=uuid.uuid4(), profile={"report_paths": ["junit.xml"]}, attempts=[])
        task = Task(code="CI-history")
        counter = 0

        async def copy_report(**kwargs: Any) -> None:
            nonlocal counter
            counter += 1
            kwargs["destination"].write_text(str(counter))

        monkeypatch.setattr(test_runs, "_copy_report", copy_report)
        first = await test_runs.save_reports(run, task, tmp_path)
        run.attempts = [{"status": "failed"}]
        second = await test_runs.save_reports(run, task, tmp_path)

        root = task_artifacts_dir(task.code)
        assert first != second
        assert (root / first[0]).read_text() == "1"
        assert (root / second[0]).read_text() == "2"
