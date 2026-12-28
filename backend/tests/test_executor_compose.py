"""The opt-in overlay must remove every worker's direct Docker socket."""

from pathlib import Path
from typing import cast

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
