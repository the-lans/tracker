#!/usr/bin/env python3
"""
Check session tools and disposable SQL/Redis connectivity without production data.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path

MODULE = (
    Path(__file__).resolve().parents[1] / "backend/services/session_test_environment.py"
)
spec = importlib.util.spec_from_file_location("test_environment", MODULE)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def main() -> None:
    task_id = uuid.uuid4()
    name = f"tracker-session-{task_id}-smoke"
    try:
        environment = module.prepare_environment(task_id, "mysql,postgres,redis")
        probe = r"""
set -eu
python3.14 - <<'PYTHON'
import ssl, sqlite3, ctypes, sysconfig
from pathlib import Path

assert Path(sysconfig.get_path("include"), "Python.h").is_file()
PYTHON
for tool in go gofmt gcc pkg-config golangci-lint gocover-cobertura uv tracker-prepare-python
do
    command -v "$tool"
done
MYSQL_PWD=tracker_test mysql --skip-ssl -h test-mysql -u root \
    -e 'CREATE DATABASE direct_test_smoke; DROP DATABASE direct_test_smoke;'
PGPASSWORD=tracker_test psql -h test-postgres -U postgres -d tracker_test \
    -v ON_ERROR_STOP=1 \
    -c 'CREATE TABLE direct_test_smoke(id int); DROP TABLE direct_test_smoke;'
redis-cli -h test-redis SET direct-test-smoke ready
redis-cli -h test-redis DEL direct-test-smoke
"""
        module.docker(
            "run",
            "--rm",
            "--name",
            name,
            "--label",
            f"{module.TASK_LABEL}={task_id}",
            "--network",
            environment["network"],
            "--memory",
            "512m",
            "--cpus",
            "1",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--tmpfs",
            "/tmp",
            "--entrypoint",
            "sh",
            os.environ.get("TRACKER_SESSION_IMAGE", "tracker-session:latest"),
            "-c",
            probe,
        )
        print("Session tools and isolated SQL/Redis connectivity passed")
    finally:
        module.docker("rm", "-f", name, required=False)
        module.cleanup_environment(task_id)
    assert (
        module.inspect_owned("network", module.network_name(task_id), task_id) is None
    )
    print("Ephemeral test environment cleanup passed")


if __name__ == "__main__":
    main()
