"""Доверенный замер RAM и swap cgroup Docker-хоста, без команд в приложениях."""

from __future__ import annotations

import json
from dataclasses import dataclass

from services import docker_executor_metrics, test_builder
from services.test_service_pool import IMAGES, LABEL, Docker, pool_name


class MemorySnapshotError(RuntimeError):
    """
    Безопасное сообщение валидации замера, без вывода команды и секретов.
    """


@dataclass(frozen=True)
class MemoryUsage:
    ram_bytes: int
    swap_bytes: int
    oom_kills: int | None = None
    cpu_periods: int | None = None
    cpu_throttled_periods: int | None = None
    cpu_throttled_usec: int | None = None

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
    # Один список вместо шести последовательных Docker CLI на каждый замер.
    output = await docker(
        "ps",
        "--no-trunc",
        "--format",
        '{"id":{{json .ID}},"name":{{json .Names}},'
        f'"pool":{{{{json (.Label "{LABEL}")}}}},'
        '"run":{{json (.Label "tracker.test_run")}},'
        '"environment":{{json (.Label "tracker.test-environment")}},'
        '"agent":{{json (.Label "tracker.test_agent")}},'
        '"service":{{json (.Label "com.docker.compose.service")}}}',
    )
    identifiers = []
    for line in output.splitlines():
        row = json.loads(line)
        if (
            row["pool"] == pool_name()
            or row["run"]
            or row["environment"] == "1"
            or row["agent"]
            or row["service"] == "test-worker"
            or row["name"].startswith("buildx_buildkit_tracker-check-")
        ):
            identifiers.append(row["id"])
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
            raise MemorySnapshotError("Контейнеры изменились во время замера памяти")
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
        raise MemorySnapshotError("Docker вернул некорректный ID контейнера")
    if test_builder.enabled():
        try:
            values = await docker_executor_metrics.measure("memory", ids=ids)
        except docker_executor_metrics.MeasurementError as exc:
            raise MemorySnapshotError(str(exc)) from exc
        return {key: MemoryUsage(**value) for key, value in values.items()}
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
        counters="- - -"
        if [ -f "$directory/cpu.stat" ]; then
            counters=$(awk '
                $1 == "nr_periods" {p=$2}
                $1 == "nr_throttled" {n=$2}
                $1 == "throttled_usec" {t=$2}
                END {if (p != "" && n != "" && t != "") print p, n, t; else print "- - -"}
            ' "$directory/cpu.stat")
        fi
        oom=-
        if [ -f "$directory/memory.events" ]; then
            oom=$(awk '$1 == "oom_kill" {print $2}' "$directory/memory.events")
            [ -n "$oom" ] || oom=-
        fi
        printf '%s %s %s %s %s\n' "$id" "$ram" "$swap" "$counters" "$oom"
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
        if len(parts) not in (3, 6, 7):
            raise MemorySnapshotError("Docker вернул некорректный счётчик памяти")
        key, ram, swap = parts[:3]
        if key not in ids or not ram.isdecimal() or not swap.isdecimal():
            raise MemorySnapshotError("Не удалось определить RAM и swap тестового контейнера")
        counters: list[int | None] = [None, None, None]
        if len(parts) >= 6:
            if any(value != "-" and not value.isdecimal() for value in parts[3:]):
                raise MemorySnapshotError("Некорректный счётчик CPU")
            counters = [int(value) if value != "-" else None for value in parts[3:6]]
        result[key] = MemoryUsage(
            ram_bytes=int(ram),
            swap_bytes=int(swap),
            oom_kills=int(parts[6]) if len(parts) == 7 and parts[6] != "-" else None,
            cpu_periods=counters[0],
            cpu_throttled_periods=counters[1],
            cpu_throttled_usec=counters[2],
        )
    return result
