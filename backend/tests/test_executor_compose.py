"""The opt-in overlay must remove every worker's direct Docker socket."""

import json
import os
import subprocess
from pathlib import Path
from typing import cast

import pytest
import yaml


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor(
    "!override",
    lambda loader, node: loader.construct_sequence(cast(yaml.SequenceNode, node), deep=True),
)


def test_worker_socket_roles_are_separate_and_executor_is_private() -> None:
    root = Path(__file__).resolve().parents[2]
    config = yaml.load((root / "docker-compose.executor.yml").read_text(), Loader=Loader)
    services = config["services"]
    roles = set()
    for name in ("worker", "session-worker", "test-worker", "backup-worker"):
        service = services[name]
        mounts = service["volumes"]
        assert not any("/var/run/docker.sock" in value for value in mounts)
        role = [value for value in mounts if ":/run/tracker-docker:ro" in value]
        assert len(role) == 1
        roles.add(role[0])
        assert service["environment"]["DOCKER_HOST"] == "unix:///run/tracker-docker/docker.sock"
        assert service["depends_on"]["docker-executor"]["condition"] == "service_healthy"
    assert len(roles) == 4
    executor = services["docker-executor"]
    assert executor["network_mode"] == "none"
    assert "ports" not in executor
    assert executor["read_only"] is True
    assert executor["cap_drop"] == ["ALL"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in executor["volumes"]


@pytest.mark.parametrize(
    "overrides", [{}, {"TEST_WORKER_CPUS": "0.5", "TEST_WORKER_MEMORY_LIMIT": "768m"}]
)
def test_effective_production_executor_config_has_consistent_limits(
    overrides: dict[str, str],
) -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--project-name",
            "tracker-config-verification",
            "--env-file",
            ".env.example",
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.prod.yml",
            "-f",
            "docker-compose.executor.yml",
            "config",
            "--format",
            "json",
        ],
        cwd=root,
        env={
            **os.environ,
            "TEST_WORKER_CPUS": "0.25",
            "TEST_WORKER_MEMORY_LIMIT": "640m",
            **overrides,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, "Объединённая конфигурация Compose должна быть валидна"
    worker = json.loads(result.stdout)["services"]["test-worker"]
    limits = worker["deploy"]["resources"]["limits"]
    assert float(worker["cpus"]) == float(limits["cpus"])
    assert worker["mem_limit"] == limits["memory"]
    assert worker["pids_limit"] == limits["pids"] == 256
