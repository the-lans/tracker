"""Очистка кеша ради допуска проверки, только если она может устранить дефицит."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from socket import gethostname
from typing import Any

import httpx

from services.container_monitor import run_docker
from services.disk_cleanup import (
    CLEANUP_REQUEST_INTERVAL,
    DOCKER_PRUNE_TIMEOUT_SECONDS,
    cleanup_lock,
    read_state,
    state_root,
)
from services.disk_monitor import MIN_FREE_INODE_RATIO, sample_filesystems
from services.docker_image_inventory import DockerImages

CACHE_MIN_AGE = timedelta(hours=24)
STATE_FILE = "test-cache-cleanup.json"


def reclaimable_cache(data: dict[str, Any], now: datetime) -> int:
    seen: set[str] = set()
    total = 0
    for row in data.get("BuildCache", []):
        if not isinstance(row, dict):
            continue
        identifier = row.get("ID")
        size = row.get("Size")
        if (
            not isinstance(identifier, str)
            or identifier in seen
            or row.get("InUse") is not False
            or row.get("Shared") is not False
            or type(size) is not int
            or size < 0
        ):
            continue
        seen.add(identifier)
        try:
            used = datetime.fromisoformat(
                (row.get("LastUsedAt") or row["CreatedAt"]).replace("Z", "+00:00")
            )
            if used.tzinfo is None or now - used < CACHE_MIN_AGE:
                continue
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        total += size
    return total


async def cache_filesystems(docker: DockerImages, samples: list[dict[str, Any]]) -> set[int]:
    """Overlay контейнера и обычные local volumes внутри DockerRootDir — один диск."""
    devices = {s["device"] for s in samples if s["path"] == "/"}
    info = await docker.get("/info")
    root = PurePosixPath(info["DockerRootDir"])
    container = await docker.get(f"/containers/{gethostname()}/json")
    mounts = sorted(
        container.get("Mounts", []), key=lambda m: len(m.get("Destination", "")), reverse=True
    )
    volumes: dict[str, Any] = {}
    for sample in samples:
        mount = next(
            (m for m in mounts if PurePosixPath(sample["path"]).is_relative_to(m["Destination"])),
            None,
        )
        if mount is None or mount.get("Type") != "volume":
            continue
        name = mount["Name"]
        if name not in volumes:
            volumes[name] = await docker.get(f"/volumes/{name}")
        volume = volumes[name]
        if (
            volume.get("Driver") == "local"
            and not volume.get("Options")
            and PurePosixPath(volume["Mountpoint"]).is_relative_to(root / "volumes")
        ):
            devices.add(sample["device"])
    return devices


async def cleanup_for_admission(details: dict[str, Any]) -> dict[str, Any]:
    disk = details.get("disk", {})
    required = disk.get("required_free_bytes")
    samples = disk.get("filesystems", [])
    result: dict[str, Any] = {"status": "skipped", "reason": "Нет надёжной оценки дефицита диска"}
    if not required or not samples or disk.get("errors"):
        return result
    if any(
        s["total_inodes"] and s["free_inodes"] / s["total_inodes"] < MIN_FREE_INODE_RATIO
        for s in samples
    ):
        return {**result, "reason": "Очистка кеша не гарантирует устранение дефицита inode"}
    deficit = max(required - s["free_bytes"] for s in samples)
    if deficit <= 0:
        return {**result, "reason": "Дефицита места нет"}
    try:
        with cleanup_lock() as owned:
            if not owned:
                return {**result, "reason": "Очистка уже выполняется"}
            now = datetime.now(UTC)
            last = read_state(STATE_FILE)
            if (
                last.get("at")
                and now - datetime.fromisoformat(last["at"]) < CLEANUP_REQUEST_INTERVAL
            ):
                return {**result, "reason": "Ожидание интервала повторной оценки", "previous": last}
            result.update(at=now.isoformat(), deficit_bytes=deficit, required_free_bytes=required)
            (state_root() / STATE_FILE).write_text(json.dumps(result))
            async with asyncio.timeout(DOCKER_PRUNE_TIMEOUT_SECONDS):
                async with DockerImages() as docker:
                    available = reclaimable_cache(await docker.get("/system/df"), now)
                    result["reclaimable_bytes"] = available
                    if available < deficit:
                        result["reason"] = "Безопасно удаляемого кеша недостаточно для запуска"
                    else:
                        devices = await cache_filesystems(docker, samples)
                        if any(
                            s["device"] not in devices and s["free_bytes"] < required
                            for s in samples
                        ):
                            result["reason"] = "Дефицит на другом или неподтверждённом диске"
                        else:
                            # Повторный замер перед удалением: место мог освободить другой процесс.
                            before, errors = sample_filesystems()
                            if (
                                errors
                                or not before
                                or {(s.path, s.device) for s in before}
                                != {(s["path"], s["device"]) for s in samples}
                                or any(
                                    s.total_inodes
                                    and s.free_inodes / s.total_inodes < MIN_FREE_INODE_RATIO
                                    for s in before
                                )
                            ):
                                result["reason"] = "Повторный замер диска недоступен"
                            elif all(s.free_bytes >= required for s in before):
                                result["reason"] = "Место уже освободилось"
                            elif any(
                                s.free_bytes + (available if s.device in devices else 0) < required
                                for s in before
                            ):
                                result["reason"] = "Повторный замер: очистки уже недостаточно"
                            else:
                                await run_docker(
                                    "builder", "prune", "-f", "--filter", "until=24h", check=True
                                )
                                after, errors = sample_filesystems()
                                result.update(
                                    status="cleaned",
                                    reason="Удалён старый неиспользуемый кеш сборки",
                                    freed_bytes=max(
                                        0,
                                        min((s.free_bytes for s in after), default=0)
                                        - min(s.free_bytes for s in before),
                                    ),
                                    measurement_errors=errors,
                                )
            (state_root() / STATE_FILE).write_text(json.dumps(result))
    except (OSError, RuntimeError, TimeoutError, ValueError, KeyError, TypeError, httpx.HTTPError):
        result.update(status="unavailable", reason="Не удалось надёжно оценить или очистить кеш")
    return result
