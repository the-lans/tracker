"""
Подключение и ограниченный потоковый разбор диагностического pytest-плагина.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from services.docker_mounts import mapped_mount_args
from services.test_run_results import PytestSummary
from services.tracker_pytest_reporter import PREFIX, START_PREFIX, SUMMARY_PREFIX

MAX_RECORDS = 10
MAX_LINE = 48_000


async def reporter_volume(
    directory: Path, root: Path, *, volumes: dict[str, Any]
) -> dict[str, Any]:
    helper = directory / "pytest-reporter"
    helper.mkdir(exist_ok=True)
    source = Path(__file__).with_name("tracker_pytest_reporter.py")
    (helper / source.name).write_text(source.read_text())
    args = await mapped_mount_args(helper, root, Path("/opt/tracker-pytest"), readonly=True)
    # mapped_mount_args проверяет том/подпуть; Compose использует тот же источник.
    fields = dict(part.split("=", 1) for part in args[1].split(",") if "=" in part)
    volume: dict[str, Any] = {
        "type": fields["type"],
        "source": fields["src"],
        "target": fields["dst"],
        "read_only": True,
    }
    if "volume-subpath" in fields:
        volume["volume"] = {"subpath": fields["volume-subpath"], "nocopy": True}
    if volume["type"] == "volume":
        declaration = {"external": True, "name": volume["source"]}
        key = volume["source"]
        # Не заменяем пользовательский том с совпавшим именем Compose.
        while key in volumes and volumes[key] != declaration:
            key += "-reporter"
        volumes[key] = declaration
        volume["source"] = key
    return volume


def reporter_command(command: str) -> str:
    # Расширение переменных происходит в приложении, не в окружении Tracker.
    return (
        'export PYTHONPATH="/opt/tracker-pytest${PYTHONPATH:+:$PYTHONPATH}"\n'
        'export PYTEST_PLUGINS="${PYTEST_PLUGINS:+$PYTEST_PLUGINS,}tracker_pytest_reporter"\n'
        + command
    )


class FailureStream:
    def __init__(self, *, redact: Callable[[str], str] | None = None) -> None:
        self.redact = redact or (lambda text: text)
        self.buffer = ""
        self.discarding = False
        self.failures: list[dict[str, str]] = []
        self.count = 0
        self.summary: PytestSummary | None = None
        self.sessions_started = 0
        self.sessions_completed = 0

    def feed(self, text: str) -> None:
        # Не сохраняем произвольные длинные строки и не парсим их хвост как маркер.
        for part in text.splitlines(keepends=True):
            end = part.endswith(("\n", "\r"))
            if not self.discarding:
                self.buffer += part
                if len(self.buffer) > MAX_LINE:
                    self.buffer = ""
                    self.discarding = True
            if end:
                if not self.discarding:
                    self._line(self.buffer.strip())
                self.buffer = ""
                self.discarding = False

    def _line(self, line: str) -> None:
        if line == START_PREFIX + "{}":
            self.sessions_started += 1
            return
        if line.startswith(SUMMARY_PREFIX):
            self._summary(line[len(SUMMARY_PREFIX) :])
            return
        if not line.startswith(PREFIX):
            return
        try:
            value = json.loads(line[len(PREFIX) :])
        except (ValueError, TypeError):
            return
        if (
            not isinstance(value, dict)
            or not all(isinstance(value.get(key), str) for key in ("nodeid", "when", "traceback"))
            or value["when"] not in {"setup", "call", "teardown"}
        ):
            return
        self.count += 1
        self.failures.append(
            {
                "nodeid": self.redact(value["nodeid"])[:1000],
                "when": value["when"],
                "traceback": self.redact(value["traceback"])[:6000],
            }
        )
        del self.failures[:-MAX_RECORDS]

    def _summary(self, record: str) -> None:
        try:
            summary = PytestSummary.model_validate_json(record)
        except ValidationError:
            return
        self.sessions_completed += 1
        previous = self.summary
        if previous is not None:
            summary.passed += previous.passed
            summary.failed += previous.failed
            summary.errors += previous.errors
            summary.coverage_failed |= previous.coverage_failed
        self.summary = summary

    @property
    def completed_summary(self) -> PytestSummary | None:
        if (
            self.count
            or not self.sessions_started
            or self.sessions_started != self.sessions_completed
        ):
            return None
        return self.summary
