"""Доверенный замер RAM и swap cgroup Docker-хоста, без команд в приложениях."""

from __future__ import annotations

import json
from dataclasses import dataclass

from services.test_service_pool import IMAGES, LABEL, Docker, pool_name


@dataclass(frozen=True)
class MemoryUsage:
    ram_bytes: int
    swap_bytes: int

    @property
    def total_bytes(self) -> int:
        return self.ram_bytes + self.swap_bytes


@dataclass(frozen=True)
class TestContainerMemory:
    id: str
    name: str
    kind: str
    memory: MemoryUsage


async def read_test_memory(docker: Docker) -> list[TestContainerMemory]:
    identifiers = []
    for selector in (
        f"label={LABEL}={pool_name()}",
        "label=tracker.test_run",
        "label=tracker.test-environment=1",
        "label=tracker.test_agent",
        "label=com.docker.compose.service=test-worker",
        "name=^/buildx_buildkit_tracker-check-",
    ):
        identifiers.extend((await docker("ps", "-q", "--filter", selector)).split())
    if not identifiers:
        return []
    output = await docker(
        "inspect",
        "--format",
        '{"id":{{json .Id}},"name":{{json .Name}},"running":{{json .State.Running}},'
        '"labels":{{json .Config.Labels}}}',
        *dict.fromkeys(identifiers),
    )
    rows = {row["id"]: row for line in output.splitlines() if (row := json.loads(line))["running"]}
    measured = await container_memory(docker, list(rows))
    result = []
    for identity, row in rows.items():
        if identity not in measured:
            raise RuntimeError("Контейнеры изменились во время замера памяти")
        labels = row.get("labels") or {}
        if labels.get(LABEL) == pool_name():
            kind = "pool"
        elif labels.get("com.docker.compose.service") == "test-worker":
            kind = "worker"
        elif "tracker.test_agent" in labels:
            kind = "agent"
        else:
            kind = "application"
        result.append(
            TestContainerMemory(identity, row["name"].lstrip("/"), kind, measured[identity])
        )
    return result


async def container_memory(docker: Docker, ids: list[str]) -> dict[str, MemoryUsage]:
    if not ids:
        return {}
    if any(len(value) != 64 or any(c not in "0123456789abcdef" for c in value) for value in ids):
        raise RuntimeError("Docker вернул некорректный ID контейнера")
    script = r"""set -eu
root=/host-cgroup
[ -f "$root/cgroup.controllers" ] || root="$root/memory"
for id do
    directory=$(find "$root" -type d \
        \( -name "$id" -o -name "docker-$id.scope" \) -print -quit)
    [ -n "$directory" ] || continue
    if [ -f "$directory/memory.current" ]; then
        ram=$(cat "$directory/memory.current") || continue
        swap=0
        if [ -f "$directory/memory.swap.current" ]; then
            swap=$(cat "$directory/memory.swap.current") || continue
        fi
        printf '%s %s %s\n' "$id" "$ram" "$swap"
    else
        counter="$directory/memory.memsw.usage_in_bytes"
        [ -f "$counter" ] || counter="$directory/memory.usage_in_bytes"
        total=$(cat "$counter") || continue
        ram=$(cat "$directory/memory.usage_in_bytes") || continue
        printf '%s %s %s\n' "$id" "$ram" "$((total > ram ? total - ram : 0))"
    fi
done
"""
    output = await docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "32m",
        "--memory-swap",
        "32m",
        "--cpus",
        "0.25",
        "--pids-limit",
        "32",
        "--mount",
        "type=bind,src=/sys/fs/cgroup,dst=/host-cgroup,readonly",
        "--entrypoint",
        "sh",
        IMAGES["redis"],
        "-c",
        script,
        "memory-reader",
        *ids,
    )
    result: dict[str, MemoryUsage] = {}
    for row in output.splitlines():
        parts = row.split()
        if len(parts) != 3:
            raise RuntimeError("Docker вернул некорректный счётчик памяти")
        key, ram, swap = parts
        if key not in ids or not ram.isdecimal() or not swap.isdecimal():
            raise RuntimeError("Не удалось определить RAM и swap тестового контейнера")
        result[key] = MemoryUsage(ram_bytes=int(ram), swap_bytes=int(swap))
    return result
