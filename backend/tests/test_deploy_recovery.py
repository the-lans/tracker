"""
Настоящие процессы SSH-обработчика: обрыв stdout и повтор без второго обновления.
"""

import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

from tests.deploy_support import load_script

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def notifier() -> ModuleType:
    return load_script("deploy_notify")


class TestRecovery:
    @pytest.mark.parametrize("block_result_file", [False, True])
    def test_reconnect(self, tmp_path: Path, block_result_file: bool) -> None:
        root = tmp_path / "server"
        for name in (
            "scripts/deploy_notify.py",
            "backend/services/deploy_templates.py",
            "backend/clients/telegram.py",
        ):
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        (root / "deploy").mkdir()
        install = root / "deploy/install.sh"
        install.write_text(
            '#!/bin/sh\necho update >> "$INSTALL_DIR/calls"\n'
            'touch "$INSTALL_DIR/started"\nsleep 1\nexit 3\n'
        )
        install.chmod(0o755)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Тест",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Тест",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(
            ["git", "-C", str(root), "commit", "--allow-empty", "-qm", "База"], env=env, check=True
        )
        binary = tmp_path / "bin"
        binary.mkdir()
        docker = binary / "docker"
        docker.write_text("#!/bin/sh\necho '{}'\n")
        docker.chmod(0o755)
        env.update(PATH=str(binary) + os.pathsep + os.environ["PATH"], INSTALL_DIR=str(root))
        context = {"RUN_ID": "123", "COMMIT_SHA": "a" * 40, "DOMAIN": "example.com"}
        args = [
            sys.executable,
            str(root / "scripts/deploy_notify.py"),
            "--update",
            "--ref",
            "a" * 40,
        ]
        if block_result_file:
            (root / ".deploy/notifications/123-1.tmp").mkdir(parents=True)
        process = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        )
        assert process.stdin and process.stdout and process.stderr
        process.stdin.write(json.dumps(context).encode())
        process.stdin.close()
        try:
            deadline = time.monotonic() + 10
            while not (root / "started").exists():
                assert process.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.01)
            os.kill(process.pid, signal.SIGHUP)
            process.stdout.close()  # Соединение потеряно, процесс должен сохранить результат.
            repeat = subprocess.run(
                args,
                input=json.dumps(context),
                text=True,
                capture_output=True,
                env=env,
                timeout=15,
                check=False,
            )
            assert repeat.returncode == 3, repeat.stderr
            assert "[deploy-managed]" in repeat.stdout
            assert process.wait(timeout=10) == 3
            assert (root / "calls").read_text().splitlines() == ["update"]
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stderr.close()

    def test_storage_fallback_keeps_lock(
        self, tmp_path: Path, notifier: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        directory = tmp_path / ".deploy"
        directory.mkdir()
        (directory / "notifications").write_text("Хранилище недоступно")
        context = {"RUN_ID": "123", "COMMIT_SHA": "a" * 40, "DOMAIN": "example.com"}
        monkeypatch.setattr(notifier, "ROOT", tmp_path)
        monkeypatch.setattr(sys, "argv", ["deploy_notify.py", "--update", "--ref", "a" * 40])
        monkeypatch.setattr(
            sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(context).encode()))
        )

        def run(context: dict[str, str], args: list[str], config: dict[str, str]) -> int:
            assert config == {}
            assert notifier.DEPLOYMENT_LOCK_FD is not None
            with (directory / "deployment.lock").open("a+") as other:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 3

        monkeypatch.setattr(notifier, "run", run)
        assert notifier.main() == 3
        assert notifier.DEPLOYMENT_LOCK_FD is None

    @pytest.mark.parametrize("restored", [False, True])
    def test_interrupted_attempt(
        self,
        *,
        notifier: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        restored: bool,
    ) -> None:
        context = {
            "RUN_ID": "123",
            "COMMIT_SHA": "a" * 40,
            "DOMAIN": "example.com",
            "STAGE": "Начало",
        }
        updates: list[list[str]] = []
        monkeypatch.setattr(notifier, "ROOT", tmp_path)

        def update(args: list[str], sender: object = None) -> int:
            updates.append(args)
            return 0

        monkeypatch.setattr(notifier, "update", update)
        checks = iter([restored, True])
        monkeypatch.setattr(notifier, "verify", lambda *a, **k: next(checks))
        assert notifier.run(context, [], {}, recovery=True, previous="b" * 40) == 1
        assert updates == ([] if restored else [["--update", "--ref", "b" * 40]])
        assert ("ROLLBACK_RESULT" in context) == (not restored)
        if not restored:
            assert context["ROLLBACK_RESULT"] == "Успешно: " + "b" * 40
