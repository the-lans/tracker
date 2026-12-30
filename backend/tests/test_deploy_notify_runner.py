"""
Серверный процесс: доставка, отсутствие дублей и результаты отката.
"""

import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from services.crypto import encrypt
from services.deploy_templates import DEFAULT_TEMPLATES
from tests.deploy_support import load_script
from tests.migration_support import run_alembic


@pytest.fixture
def runner() -> ModuleType:
    return load_script("deploy_notify")


@pytest.fixture
def context() -> dict[str, str]:
    return {
        "RUN_ID": "123",
        "COMMIT_SHA": "a" * 40,
        "RUN_URL": "https://example.com/run/123",
        "DOMAIN": "example.com",
        "STAGE": "Подготовка",
        "STATUS": "Начало",
    }


CONFIG = {
    "deploy_telegram_enabled": True,
    "deploy_telegram_waiting_enabled": True,
    "token": "123456:" + "x" * 30,
    "deploy_telegram_channel": "-100123",
    "deploy_telegram_templates": DEFAULT_TEMPLATES,
}


class TestSender:
    def test_delivery_failure(
        self,
        *,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        deliver = Mock(side_effect=OSError("https://api.telegram.org/bot" + str(CONFIG["token"])))
        monkeypatch.setattr(runner._telegram.TelegramClient, "send_message", deliver)
        for _ in range(2):
            sender = runner.Sender(context, CONFIG, tmp_path)
            for event in ("start", "waiting", "waiting", "success", "failure"):
                sender.send(event)
        assert deliver.call_count == 3
        assert str(CONFIG["token"]) not in capsys.readouterr().out
        with closing(sqlite3.connect(tmp_path / "123-1.sqlite3")) as state:
            assert set(state.execute("SELECT name FROM events").fetchall()) == {
                (x,) for x in ("start", "waiting", "final")
            }

    @pytest.mark.parametrize("read_only", [False, True])
    def test_state_connection_closed(
        self,
        *,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        read_only: bool,
    ) -> None:
        connections: list[sqlite3.Connection] = []
        connect = sqlite3.connect

        def tracked_connect(path: Path, *, timeout: float) -> sqlite3.Connection:
            state = connect(path, timeout=timeout)
            connections.append(state)
            if read_only:
                state.execute("PRAGMA query_only = ON")
            return state

        def deliver(*_args: object) -> None:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connections[-1].execute("SELECT 1")

        monkeypatch.setattr(runner.sqlite3, "connect", tracked_connect)
        delivery = Mock(side_effect=deliver)
        monkeypatch.setattr(runner._telegram.TelegramClient, "send_message", delivery)
        sender = runner.Sender(context, CONFIG, tmp_path)
        if read_only:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                sender._send("start")
            delivery.assert_not_called()
        else:
            sender._send("start")
            sender._send("start")
            delivery.assert_called_once()
            assert len(connections) == 2
        for state in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                state.execute("SELECT 1")

    @pytest.mark.parametrize(
        "overrides,event",
        [
            ({"deploy_telegram_enabled": False}, "start"),
            ({"token": ""}, "start"),
            ({"deploy_telegram_channel": ""}, "start"),
            ({"deploy_telegram_waiting_enabled": False}, "waiting"),
        ],
    )
    def test_disabled(
        self,
        *,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        overrides: dict[str, object],
        event: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        deliver = Mock()
        monkeypatch.setattr(runner._telegram.TelegramClient, "send_message", deliver)
        runner.Sender(context, {**CONFIG, **overrides}, tmp_path).send(event)
        deliver.assert_not_called()

    def test_new_attempt(
        self,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        deliver = Mock()
        monkeypatch.setattr(runner._telegram.TelegramClient, "send_message", deliver)
        runner.Sender(context, CONFIG, tmp_path).send("start")
        runner.Sender({**context, "RUN_ATTEMPT": "2"}, CONFIG, tmp_path).send("start")
        assert deliver.call_count == 2


class TestDeployment:
    @pytest.mark.parametrize(
        "code,healthy,rollback_code,expected",
        [
            (0, True, 0, "success"),
            (3, True, 0, "failure"),
            (1, True, 0, "failure"),
            (0, False, 0, "failure"),
            (1, True, 1, "failure"),
        ],
    )
    def test_result(
        self,
        *,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        code: int,
        healthy: bool,
        rollback_code: int,
        expected: str,
    ) -> None:
        monkeypatch.setattr(runner, "ROOT", tmp_path)
        (tmp_path / ".deploy").mkdir()
        (tmp_path / ".deploy/previous_ref").write_text("b" * 40)
        update = Mock(side_effect=[code, rollback_code])
        verify = Mock(side_effect=[healthy, True])
        events: list[str] = []
        monkeypatch.setattr(runner, "update", update)
        monkeypatch.setattr(runner, "verify", verify)
        monkeypatch.setattr(runner.Sender, "send", lambda self, event: events.append(event))
        result = runner.run(context, [], CONFIG)
        assert events == ["start", expected]
        assert (result == 0) == (expected == "success")
        if expected == "failure" and code != 3:
            assert "ROLLBACK_RESULT" in context
            assert update.call_count == 2
        else:
            assert update.call_count == 1

    def test_waiting_once(
        self,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(runner, "ROOT", tmp_path)
        (tmp_path / "deploy").mkdir()
        script = tmp_path / "deploy/install.sh"
        script.write_text(
            "#!/bin/sh\n"
            'echo "[install.sh] [deploy-stage] Ожидание активных сессий"\n'
            'echo "[install.sh] [deploy-event] waiting"\n'
            'echo "[install.sh] [deploy-event] waiting"\n'
            'echo "[install.sh] Ошибка: работы не завершились за 60 мин"\n'
            "exit 3\n"
        )
        script.chmod(0o755)
        delivered: list[dict[str, str]] = []

        def deliver(self: object, channel: str, message: str) -> None:
            delivered.append({"chat_id": channel, "text": message})

        monkeypatch.setattr(runner._telegram.TelegramClient, "send_message", deliver)
        assert runner.run(context, ["--update"], CONFIG) == 3
        assert len(delivered) == 3
        assert "Активные сессии не завершились" in delivered[-1]["text"]
        assert "Откат:" not in delivered[-1]["text"]

    def test_storage_failure(
        self,
        runner: ModuleType,
        tmp_path: Path,
        context: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(runner, "ROOT", tmp_path)
        (tmp_path / ".deploy").write_text("недоступный каталог")
        monkeypatch.setattr(runner, "update", Mock(return_value=0))
        monkeypatch.setattr(runner, "verify", Mock(return_value=True))
        assert runner.run(context, [], CONFIG) == 0


class TestVerification:
    @pytest.mark.parametrize("version,expected", [("aaa", True), ("bbb", False)])
    def test_health_check(
        self,
        runner: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        version: str,
        expected: bool,
    ) -> None:
        responses = [
            io.BytesIO(json.dumps({"version": version}).encode()),
            io.BytesIO(b'<div id="root"></div>'),
        ]
        monkeypatch.setattr(runner.urllib.request, "urlopen", lambda *a, **k: responses.pop(0))
        assert runner.verify("aaa", "example.com", timeout=0) is expected


class TestSnapshot:
    async def test_decryption(
        self,
        runner: ModuleType,
        scratch_database: str,
    ) -> None:

        run_alembic(scratch_database, "upgrade", "head")
        engine = create_async_engine(scratch_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE system_settings SET deploy_telegram_enabled=true, "
                        "deploy_telegram_waiting_enabled=true, deploy_telegram_channel='-100123', "
                        "deploy_telegram_token_encrypted=:token, "
                        "deploy_telegram_templates=CAST(:templates AS json)"
                    ),
                    {
                        "token": encrypt("тестовый токен"),
                        "templates": json.dumps(DEFAULT_TEMPLATES),
                    },
                )
            result = subprocess.run(
                [sys.executable, "-c", runner._SNAPSHOT],
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ, "DATABASE_URL": scratch_database},
                capture_output=True,
                text=True,
                check=True,
            )
            config = json.loads(result.stdout)
            assert config["token"] == "тестовый токен"
            assert config["deploy_telegram_enabled"] is True
            assert config["deploy_telegram_channel"] == "-100123"
            assert config["deploy_telegram_templates"] == DEFAULT_TEMPLATES
            assert "deploy_telegram_token_encrypted" not in config
        finally:
            await engine.dispose()
