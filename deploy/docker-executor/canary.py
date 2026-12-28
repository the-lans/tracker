import concurrent.futures
import datetime
import json
import pathlib
import subprocess
import sys
import uuid

root = pathlib.Path(sys.argv[1])
task = str(uuid.uuid4())
prefix = "tracker-session-" + task + "-"
report = {
    "started_at": datetime.datetime.now(datetime.UTC).isoformat(),
    "task_id": task,
    "checks": [],
    "limitations": [
        "Full rootless build and backend session checks run separately from this basic smoke test.",
        "These checks do not run a real LLM turn or resume a production task.",
    ],
}
resources = []


def docker(role, *args, input=None, expected=0):
    cmd = [
        "docker",
        "--host",
        "unix://" + str(root / "sockets" / role / "docker.sock"),
        *args,
    ]
    p = subprocess.run(
        cmd, input=input, check=False, capture_output=True, text=True, timeout=90
    )
    if p.returncode != expected:
        raise RuntimeError(
            f"{role}: {args[0]} returned {p.returncode}; " + p.stderr[-1500:]
        )
    return p.stdout


def check(name, fn):
    try:
        fn()
        report["checks"].append({"name": name, "passed": True})
        print("PASS", name, flush=True)
    except Exception as e:
        report["checks"].append({"name": name, "passed": False, "error": str(e)})
        print("FAIL", name, str(e), flush=True)
        raise


def session(name, code, *extra, input=None, role="sessions"):
    return docker(
        role,
        "run",
        "--rm",
        "-i",
        "--name",
        prefix + name,
        "--label",
        "tracker.task=" + task,
        "--network",
        "tracker-llm-sessions",
        *extra,
        "tracker-runner-python:latest",
        "-c",
        code,
        input=input,
    )


def forbidden(args, role="sessions"):
    p = subprocess.run(
        [
            "docker",
            "--host",
            "unix://" + str(root / "sockets" / role / "docker.sock"),
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if p.returncode == 0 or "Docker executor:" not in p.stderr:
        raise RuntimeError("Expected policy rejection: " + p.stderr[-300:])


def check_mounts():
    # Read actual worker metadata; verify the endpoint cannot expose its environment.
    data = json.loads(docker("sessions", "inspect", "tracker-session-worker-1"))[0]
    assert "Env" not in data.get("Config", {})
    assert any(m["Destination"] == "/data/repos" for m in data["Mounts"])
    assert not any(m["Destination"] == "/var/run/docker.sock" for m in data["Mounts"])


def parallel():
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        futs = [
            pool.submit(
                session,
                "parallel" + str(i),
                'import time; time.sleep(.2); print("done")',
            )
            for i in range(2)
        ]
        assert all(f.result().strip() == "done" for f in futs)


def cancel():
    name = prefix + "cancel"
    resources.append(("sessions", name))
    docker(
        "sessions",
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--label",
        "tracker.task=" + task,
        "--network",
        "none",
        "tracker-runner-python:latest",
        "-c",
        "import time;time.sleep(60)",
    )
    docker("sessions", "stop", "--time", "1", name)
    import time

    for _ in range(50):
        listing = docker("sessions", "ps", "-aq", "--filter", "name=" + name)
        if not listing.strip():
            break
        time.sleep(0.1)
    else:
        raise AssertionError("cancelled container was not removed")


def backup():
    name = "tracker-backup-canary-" + task
    resources.append(("backup", name))
    docker(
        "backup",
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--label",
        "tracker.backup-verify=1",
        "--network",
        "none",
        "-e",
        "POSTGRES_PASSWORD=canary-only",
        "postgres:15-alpine",
    )
    import time

    for _ in range(40):
        p = subprocess.run(
            [
                "docker",
                "--host",
                "unix://" + str(root / "sockets" / "backup" / "docker.sock"),
                "exec",
                name,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "postgres",
            ],
            check=False,
            capture_output=True,
            timeout=10,
        )
        if p.returncode == 0:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("canary postgres not ready")
    sql = "CREATE TABLE executor_canary(value integer); INSERT INTO executor_canary VALUES (42);"
    docker(
        "backup",
        "exec",
        "-i",
        name,
        "psql",
        "-U",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        input=sql,
    )
    dump = docker(
        "backup", "exec", name, "pg_dump", "-U", "postgres", "--table=executor_canary"
    )
    docker(
        "backup",
        "exec",
        name,
        "psql",
        "-U",
        "postgres",
        "-c",
        "DROP TABLE executor_canary",
    )
    docker(
        "backup",
        "exec",
        "-i",
        name,
        "psql",
        "-U",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        input=dump,
    )
    assert (
        docker(
            "backup",
            "exec",
            name,
            "psql",
            "-U",
            "postgres",
            "-tAc",
            "SELECT value FROM executor_canary",
        ).strip()
        == "42"
    )
    docker("backup", "rm", "-f", name)


def persistence():
    volume = "tracker-check-" + uuid.uuid4().hex + "-canary"
    runid = str(uuid.uuid4())
    docker(
        "sessions", "volume", "create", "--label", "tracker.test_run=" + runid, volume
    )
    try:
        mount = "type=volume,source=" + volume + ",target=/state"
        assert (
            session(
                "persist1",
                'open("/state/checkpoint","w").write("saved"); print("saved")',
                "--mount",
                mount,
            ).strip()
            == "saved"
        )
        assert (
            session(
                "persist2", 'print(open("/state/checkpoint").read())', "--mount", mount
            ).strip()
            == "saved"
        )
    finally:
        docker("sessions", "volume", "rm", volume)


def stream():
    assert (
        session(
            "stream", "import sys; print(sys.stdin.read().upper())", input="hello"
        ).strip()
        == "HELLO"
    )


def renderer():
    assert (
        docker(
            "maintenance",
            "run",
            "--rm",
            "--name",
            "tracker-image-profile-" + uuid.uuid4().hex,
            "--network",
            "none",
            "tracker-runner-python:latest",
            "-c",
            "print(42)",
        ).strip()
        == "42"
    )


try:
    check(
        "executor-health",
        lambda: subprocess.run(
            [
                "docker",
                "exec",
                "tracker-docker-executor-canary",
                "/executor",
                "healthcheck",
            ],
            check=True,
            capture_output=True,
        ),
    )
    check("worker-mount-discovery-without-secrets", check_mounts)
    check("interactive-stdin-stdout", stream)
    check("parallel-container-launches", parallel)
    check("cancel-and-cleanup", cancel)
    check("persistent-checkpoint-between-container-starts", persistence)
    check("backup-sql-dump-and-restore-over-exec-stdin", backup)
    base = [
        "run",
        "--rm",
        "--name",
        prefix + "forbidden",
        "--label",
        "tracker.task=" + task,
        "--network",
        "none",
    ]
    check(
        "reject-privileged-container",
        lambda: forbidden(
            [*base, "--privileged", "tracker-runner-python:latest", "-c", "print(1)"]
        ),
    )
    check(
        "reject-host-root-mount",
        lambda: forbidden(
            [*base, "-v", "/:/host", "tracker-runner-python:latest", "-c", "print(1)"]
        ),
    )
    check(
        "reject-docker-socket-mount",
        lambda: forbidden(
            [
                *base,
                "-v",
                "/var/run/docker.sock:/var/run/docker.sock",
                "tracker-runner-python:latest",
                "-c",
                "print(1)",
            ]
        ),
    )
    check(
        "reject-deployment-service-stop",
        lambda: forbidden(["stop", "tracker-postgres-1"]),
    )
    check(
        "reject-other-role-worker-inspection",
        lambda: forbidden(["inspect", "tracker-worker-1"]),
    )
    check("maintenance-profile-renderer", renderer)
    check(
        "maintenance-container-list",
        lambda: docker("maintenance", "ps", "--format", "{{.Names}}"),
    )
    report["passed"] = True
finally:
    for role, name in resources:
        subprocess.run(
            [
                "docker",
                "--host",
                "unix://" + str(root / "sockets" / role / "docker.sock"),
                "rm",
                "-f",
                name,
            ],
            check=False,
            capture_output=True,
            timeout=20,
        )
    report["finished_at"] = datetime.datetime.now(datetime.UTC).isoformat()
    (root / "canary-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
