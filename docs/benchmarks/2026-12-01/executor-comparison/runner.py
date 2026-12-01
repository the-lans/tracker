"""Compare local Claude Code and Codex against one model on isolated source copies.

Uses existing CLI installations and an existing OpenAI/Anthropic-compatible proxy.
Never starts containers. Raw CLI output and source copies stay in the private run dir.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import http.client
import json
import os
import platform
import socket
import subprocess
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FILES = (
    "app/domain/ab/context.py",
    "app/domain/ab/play.py",
    "app/domain/ab/characters.py",
)
TARGETS = {
    "CLIENT_PLATFORM_HEADER",
    "CLIENT_DEVICE_HEADER",
    "CLIENT_PURE_DEVICE_HEADER",
    "CLIENT_INSTALL_HEADER",
    "CLIENT_VERSION_HEADER",
    "GEO_UNAVAILABLE_EVENT",
    "AUTH_CONTEXT_FAILED_EVENT",
    "AUTH_CONTEXT_DROPPED_EVENT",
    "RECOMMENDATION_UNAVAILABLE_EVENT",
    "WRITE_ERROR",
    "WRITE_DROPPED",
    "WRITE_SUCCESS",
    "WRITE_SKIPPED",
    "PLAY_UNAVAILABLE_EVENT",
    "CONFIG_UNAVAILABLE_EVENT",
    "PARAMETERS_UNAVAILABLE_EVENT",
    "LOOKUP_UNAVAILABLE_EVENT",
    "LOOKUP_INCOMPLETE_EVENT",
}
PROMPT = """Refactor only the three Python files listed in REQUIREMENTS.json.
Extract every string listed there into a meaningful module-level named constant.
Replace its executable-code occurrences, preserving the exact string values and behavior.
Put shared constants in context.py and import them where needed. Keep unrelated code,
comments and existing public interfaces unchanged. Do not introduce any dependencies.
Do not access files outside this workspace, the network, Docker or external systems.
Do not delegate, commit or push. This is a bounded editing benchmark, not a full review.
After editing, run python3.14 verify.py and fix any failures. Do not run any other tests.
Finish with a concise Russian summary of changes and the verification result.
"""


def load(path: Path) -> dict:
    return json.loads(path.read_text())


def constants(trees: dict[str, ast.Module]) -> dict[str, object]:
    result = {}
    for tree in trees.values():
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                name = node.targets[0]
                if isinstance(name, ast.Name) and name.id.isupper():
                    try:
                        result[name.id] = ast.literal_eval(node.value)
                    except (ValueError, TypeError):
                        pass
    return result


def normalized(source: dict[str, str]) -> str:
    trees = {name: ast.parse(text) for name, text in source.items()}
    values = constants(trees)

    class Normalize(ast.NodeTransformer):
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load) and node.id in values:
                return ast.copy_location(ast.Constant(values[node.id]), node)
            return node

        def visit_Assign(self, node):
            if (
                len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in values
            ):
                return None
            return self.generic_visit(node)

        def visit_ImportFrom(self, node):
            if node.module == "app.domain.ab.context":
                names = [x for x in node.names if x.name not in values]
                if not names:
                    return None
                node.names = names
            return node

    return "\n".join(
        ast.dump(Normalize().visit(trees[n]), include_attributes=False)
        for n in sorted(trees)
    )


def verify(root: Path) -> dict:
    requirements = load(root / "REQUIREMENTS.json")
    source = {n: (root / n).read_text() for n in FILES}
    for name, text in source.items():
        compile(text, name, "exec")
    errors = []
    if (
        hashlib.sha256(normalized(source).encode()).hexdigest()
        != requirements["semantic_sha256"]
    ):
        errors.append("Normalized AST changed beyond constant extraction")
    extracted = constants({n: ast.parse(s) for n, s in source.items()})
    for name, value in requirements.get("existing_constants", {}).items():
        if name not in extracted or repr(extracted[name]) != value:
            errors.append(f"Existing constant changed: {name}")
    for value in requirements["strings"]:
        if value not in extracted.values():
            errors.append(f"Missing constant for {value!r}")
    for name, text in source.items():
        tree = ast.parse(text)
        definitions = {
            id(v)
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id.isupper() for t in node.targets)
            for v in ast.walk(node.value)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and node.value in requirements["strings"]
                and id(node) not in definitions
            ):
                errors.append(f"Inline target string remains in {name}:{node.lineno}")
    if errors:
        raise ValueError("\n".join(errors))
    return {
        "passed": True,
        "files": len(source),
        "target_strings": len(requirements["strings"]),
    }


def prepare(root: Path, archive: Path) -> dict:
    if root.exists():
        raise ValueError("Run directory must not already exist")
    root.mkdir(mode=0o700, parents=True)
    source = {}
    with tarfile.open(archive) as tar:
        for name in FILES:
            file = tar.extractfile(name)
            if file is None:
                raise ValueError(f"Missing {name}")
            source[name] = file.read().decode()
    trees = {n: ast.parse(s) for n, s in source.items()}
    values = {
        k: v for k, v in constants(trees).items() if k in TARGETS and isinstance(v, str)
    }
    if not values:
        raise ValueError("No expected RR-20796 constants found")

    class Seed(ast.NodeTransformer):
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load) and node.id in values:
                return ast.copy_location(ast.Constant(values[node.id]), node)
            return node

        def visit_Assign(self, node):
            if any(isinstance(t, ast.Name) and t.id in values for t in node.targets):
                return None
            return self.generic_visit(node)

        def visit_ImportFrom(self, node):
            if node.module == "app.domain.ab.context":
                node.names = [x for x in node.names if x.name not in values]
                if not node.names:
                    return None
            return node

    # AST unparse changes layout equally in both inputs; no business code is executed.
    seed = {
        n: ast.unparse(ast.fix_missing_locations(Seed().visit(t))) + "\n"
        for n, t in trees.items()
    }
    assert normalized(source) == normalized(seed), "Seeding changed behavior AST"
    manifest = {
        "existing_constants": {
            k: repr(v)
            for k, v in constants({n: ast.parse(s) for n, s in seed.items()}).items()
        },
        "files": list(FILES),
        "strings": sorted(set(values.values())),
        "semantic_sha256": hashlib.sha256(normalized(seed).encode()).hexdigest(),
        "source_sha256": {
            n: hashlib.sha256(s.encode()).hexdigest() for n, s in source.items()
        },
        "seed_sha256": {
            n: hashlib.sha256(s.encode()).hexdigest() for n, s in seed.items()
        },
    }
    for executor in ("claude", "codex"):
        workspace = root / executor
        for name, text in seed.items():
            dest = workspace / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        (workspace / "REQUIREMENTS.json").write_text(
            json.dumps(manifest, indent=2) + "\n"
        )
        (workspace / "verify.py").write_text(
            Path(__file__).read_text().split("def prepare(")[0]
            + '\nif __name__ == "__main__":\n'
            + "    print(json.dumps(verify(Path(__file__).parent)))\n"
        )
        subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        subprocess.run(["git", "-C", str(workspace), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "-c",
                "user.name=Benchmark",
                "-c",
                "user.email=benchmark@localhost",
                "commit",
                "-qm",
                "Identical benchmark input",
            ],
            check=True,
        )
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


class Relay(ThreadingHTTPServer):
    daemon_threads = True


def relay_handler(connection: dict, route: dict, records: list, lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_POST(self):
            started = time.monotonic()
            variant = self.path.split("/")[1]
            path = self.path.removeprefix("/" + variant)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body["model"] = route["prefix"] + "/" + route["model"]
            if variant == "claude":
                body.setdefault("output_config", {})["effort"] = route["effort"]
            else:
                body.setdefault("reasoning", {})["effort"] = route["effort"]
            headers_sent = False
            upstream = http.client.HTTPConnection(
                "127.0.0.1", connection["port"], timeout=600
            )
            record = {
                "variant": variant,
                "path": path,
                "model": route["model"],
                "effort": route["effort"],
                "request_bytes": len(json.dumps(body).encode()),
            }
            try:
                upstream.request(
                    "POST",
                    path,
                    body=json.dumps(body).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + connection["api_key"],
                        "anthropic-version": self.headers.get(
                            "anthropic-version", "2023-06-01"
                        ),
                    },
                )
                response = upstream.getresponse()
                record.update(
                    status=response.status,
                    headers_ms=(time.monotonic() - started) * 1000,
                )
                self.send_response(response.status)
                self.send_header(
                    "Content-Type",
                    response.getheader("Content-Type", "application/json"),
                )
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True
                count = 0
                while chunk := response.read1(65536):
                    if not count:
                        record["first_chunk_ms"] = (time.monotonic() - started) * 1000
                    count += len(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                record.update(response_bytes=count, completed=True)
            except (OSError, http.client.HTTPException) as exc:
                record.update(completed=False, error_type=type(exc).__name__)
                if not headers_sent:
                    self.send_response(502)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                self.close_connection = True
            finally:
                upstream.close()
                record["duration_ms"] = (time.monotonic() - started) * 1000
                with lock:
                    records.append(record)

    return Handler


def run(
    root: Path, connection: dict, route: dict, order: list[str], timeout: int
) -> None:
    records, lock = [], threading.Lock()
    server = Relay(("127.0.0.1", 0), relay_handler(connection, route, records, lock))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    results = []
    runtime = {
        "python": platform.python_version(),
        "platform": platform.system() + " " + platform.machine(),
        "cli_versions": {
            name: subprocess.check_output([name, "--version"], text=True).strip()
            for name in ("claude", "codex")
        },
    }
    try:
        for variant in order:
            probe = http.client.HTTPConnection(
                "127.0.0.1", connection["port"], timeout=10
            )
            try:
                probe.request(
                    "GET",
                    "/v1/models",
                    headers={"Authorization": "Bearer " + connection["api_key"]},
                )
                response = probe.getresponse()
                response.read()
                if response.status != 200:
                    raise RuntimeError("Proxy preflight failed")
            finally:
                probe.close()
            workspace = root / variant
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("ANTHROPIC_", "OPENAI_", "CLAUDE_"))
            }
            env.update(
                BENCHMARK_API_KEY="local-relay",
                ANTHROPIC_API_KEY="local-relay",
                ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}/claude",
                CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1",
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            )
            if variant == "claude":
                cmd = [
                    "claude",
                    "-p",
                    "--model",
                    route["model"],
                    "--effort",
                    route["effort"],
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--setting-sources",
                    "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--tools",
                    "Read,Edit,Write,Bash,Glob,Grep",
                    "--allowedTools",
                    "Read,Edit,Write,Bash,Glob,Grep",
                ]
                env["CLAUDE_CONFIG_DIR"] = str(root / "claude-config")
            else:
                (root / "codex-config").mkdir(exist_ok=True, mode=0o700)
                env["CODEX_HOME"] = str(root / "codex-config")
                cmd = [
                    "codex",
                    "exec",
                    "--ignore-user-config",
                    "--ignore-rules",
                    "--json",
                    "-s",
                    "workspace-write",
                    "-c",
                    'approval_policy="never"',
                    "-c",
                    'model_provider="benchmark"',
                    "-m",
                    route["model"],
                    "-c",
                    f'model_reasoning_effort="{route["effort"]}"',
                    "-c",
                    'model_providers.benchmark.name="Benchmark"',
                    "-c",
                    f'model_providers.benchmark.base_url="http://127.0.0.1:{port}/codex/v1"',
                    "-c",
                    'model_providers.benchmark.env_key="BENCHMARK_API_KEY"',
                    "-c",
                    'model_providers.benchmark.wire_api="responses"',
                    "-",
                ]
            started = time.monotonic()
            with (
                (root / f"{variant}.private.jsonl").open("w") as stdout,
                (root / f"{variant}.private.stderr").open("w") as stderr,
            ):
                proc = subprocess.Popen(
                    cmd,
                    cwd=workspace,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=True,
                )
                timed_out = False
                try:
                    proc.communicate(PROMPT.encode(), timeout=timeout)
                except subprocess.TimeoutExpired:
                    import signal

                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                    timed_out = True
            result = {
                "variant": variant,
                "wall_s": time.monotonic() - started,
                "exit_code": proc.returncode,
                "timed_out": timed_out,
            }
            try:
                result["verification"] = verify(workspace)
            except (ValueError, SyntaxError) as exc:
                result["verification"] = {"passed": False, "error": str(exc)}
            # Detect modifications outside the explicitly authorized task files.
            changed = subprocess.check_output(
                ["git", "-C", str(workspace), "diff", "--name-only"], text=True
            ).splitlines()
            untracked = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(workspace),
                    "ls-files",
                    "--others",
                    "--exclude-standard",
                ],
                text=True,
            ).splitlines()
            result["changed_files"] = changed
            result["unexpected_files"] = [
                n
                for n in changed + untracked
                if n not in FILES and "__pycache__/" not in n
            ]
            result["verification"]["passed"] &= not result["unexpected_files"]
            variant_requests = [r for r in records if r["variant"] == variant]
            result["transport_valid"] = bool(variant_requests) and all(
                r.get("status") == 200 and r.get("completed") for r in variant_requests
            )
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            (root / "results.json").write_text(
                json.dumps(
                    {
                        "runtime": runtime,
                        "model": route["model"],
                        "effort": route["effort"],
                        "order": order,
                        "results": results,
                        "requests": records,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            )
    finally:
        server.shutdown()
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--source-tar", type=Path)
    parser.add_argument("--connection", type=Path)
    parser.add_argument("--route", type=Path)
    parser.add_argument("--order", default="claude,codex")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument(
        "--ssh-host", help="Optional existing proxy host, e.g. user@server"
    )
    parser.add_argument("--proxy-host", help="Proxy address reachable from SSH host")
    args = parser.parse_args()
    if args.source_tar:
        prepare(args.root, args.source_tar)
    if args.connection and args.route:
        connection = load(args.connection)
        connection.setdefault("port", 18763)
        order = args.order.split(",")
        if sorted(order) != ["claude", "codex"]:
            parser.error("--order must contain claude and codex once each")
        tunnel = None
        try:
            if args.ssh_host:
                if not args.proxy_host:
                    parser.error("--proxy-host is required with --ssh-host")
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    connection["port"] = sock.getsockname()[1]
                tunnel = subprocess.Popen(
                    [
                        "ssh",
                        "-N",
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "ExitOnForwardFailure=yes",
                        "-o",
                        "ServerAliveInterval=15",
                        "-o",
                        "ServerAliveCountMax=3",
                        "-L",
                        f"127.0.0.1:{connection['port']}:{args.proxy_host}:8317",
                        args.ssh_host,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                for _ in range(100):
                    if tunnel.poll() is not None:
                        raise RuntimeError("SSH tunnel exited before benchmark")
                    try:
                        with socket.create_connection(
                            ("127.0.0.1", connection["port"]), timeout=0.1
                        ):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("SSH tunnel did not become ready")
            run(args.root, connection, load(args.route), order, args.timeout)
        finally:
            if tunnel is not None:
                tunnel.terminate()
                tunnel.wait(timeout=10)


if __name__ == "__main__":
    main()
