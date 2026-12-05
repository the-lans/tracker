"""
Проверка канала секрета на настоящем Docker с искусственным токеном.
"""

import json
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.deploy_support import load_script


class TestSnapshotLogging:
    @pytest.mark.parametrize("alternate", [False, True])
    def test_no_secret_logs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alternate: bool
    ) -> None:
        image = "tracker-backend:smoke"
        if subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, check=False
        ).returncode:
            pytest.skip("Для проверки Docker-логов нужен локальный backend smoke-образ")
        runner = load_script("deploy_notify")
        project = "tracker105-logging-" + uuid.uuid4().hex[:8]
        (tmp_path / "docker-compose.yml").write_text(
            json.dumps(
                {
                    "services": {
                        "backend": {
                            "image": image,
                            "network_mode": "none",
                            "logging": {"driver": "local", "options": {"max-size": "1m"}},
                        }
                    }
                }
            )
        )
        if alternate:
            (tmp_path / "docker-compose.yml").rename(tmp_path / "alternate.yml")
            (tmp_path / ".env").write_text("COMPOSE_FILE=alternate.yml\n")
            (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        monkeypatch.setattr(runner, "ROOT", tmp_path)
        monkeypatch.setattr(
            runner,
            "_SNAPSHOT",
            "import json,time; "
            "print(json.dumps({'token':'FAKE_REVIEW_TOKEN'}),flush=True); time.sleep(3)",
        )
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", project)
        monkeypatch.delenv("COMPOSE_FILE", raising=False)
        with ThreadPoolExecutor() as pool:
            result = pool.submit(runner.snapshot)
            container = ""
            deadline = time.monotonic() + 10
            try:
                while not container and time.monotonic() < deadline:
                    container = subprocess.check_output(
                        [
                            "docker",
                            "ps",
                            "-q",
                            "--filter",
                            f"label=com.docker.compose.project={project}",
                        ],
                        text=True,
                    ).strip()
                    if not container:
                        assert not result.done(), "Контейнер снимка завершился до проверки"
                        time.sleep(0.05)
                assert container
                driver = subprocess.check_output(
                    ["docker", "inspect", "-f", "{{.HostConfig.LogConfig.Type}}", container],
                    text=True,
                ).strip()
                assert driver == "none"
                logs = subprocess.run(
                    ["docker", "logs", container], text=True, capture_output=True, check=False
                )
                assert "FAKE_REVIEW_TOKEN" not in logs.stdout + logs.stderr
                assert result.result(timeout=10)["token"] == "FAKE_REVIEW_TOKEN"
            finally:
                if container:
                    subprocess.run(
                        ["docker", "rm", "-f", container], capture_output=True, check=False
                    )
