"""
Ранняя проверка входного окружения и свободного места без постоянного опроса.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from services.errors import ValidationError
from services.test_profile_types import TestProfile
from services.test_resources import MIB
from services.test_service_pool import IMAGES, Docker

STORAGE_PROBE_PIDS_LIMIT = 32
KIB_BYTES = 1024


def validate_environment(profile: TestProfile, environment: dict[str, Any]) -> None:
    missing = [
        name
        for name in profile.required_environment
        if environment.get(name) is None or not str(environment[name]).strip()
    ]
    if missing:
        raise ValidationError("Не заданы обязательные переменные: " + ", ".join(missing))


def validate_storage(path: Path, profile: TestProfile) -> None:
    while not path.exists():
        path = path.parent
    stats = os.statvfs(path)
    free_bytes = stats.f_bavail * stats.f_frsize
    if free_bytes <= 0 or free_bytes < profile.min_free_disk_mb * MIB:
        raise ValidationError("Недостаточно свободного места в хранилище тестов")
    if stats.f_files and (stats.f_favail <= 0 or stats.f_favail < profile.min_free_inodes):
        raise ValidationError("Недостаточно свободных inodes в хранилище тестов")


async def validate_docker_storage(docker: Docker, profile: TestProfile) -> None:
    if not (profile.min_free_disk_mb or profile.min_free_inodes):
        return  # Docker уже проверяется при разборе Compose; дополнительных опросов нет.
    from services import test_builder

    if test_builder.enabled():
        from services.docker_executor_metrics import measure

        stats = await measure("storage")
        if stats["free_bytes"] < max(1, profile.min_free_disk_mb * MIB):
            raise ValidationError("Недостаточно свободного места в хранилище Docker")
        if stats["free_inodes"] < max(1, profile.min_free_inodes):
            raise ValidationError("Недостаточно свободных inodes в хранилище Docker")
        return
    root = json.loads(await docker("info", "--format", "{{json .DockerRootDir}}"))
    if not isinstance(root, str) or not root.startswith("/") or "," in root:
        raise ValidationError("Docker вернул некорректный путь хранилища")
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
        "--pids-limit",
        str(STORAGE_PROBE_PIDS_LIMIT),
        "--mount",
        f"type=bind,src={root},dst=/storage,readonly",
        "--entrypoint",
        "sh",
        IMAGES["redis"],
        "-c",
        "df -Pk /storage | tail -1; df -Pi /storage | tail -1",
    )
    rows = output.splitlines()
    try:
        free_kb, free_inodes = int(rows[0].split()[3]), int(rows[1].split()[3])
    except (ValueError, IndexError) as exc:
        raise ValidationError("Не удалось определить свободное место Docker") from exc
    if free_kb * KIB_BYTES < max(1, profile.min_free_disk_mb * MIB):
        raise ValidationError("Недостаточно свободного места в хранилище Docker")
    if free_inodes < max(1, profile.min_free_inodes):
        raise ValidationError("Недостаточно свободных inodes в хранилище Docker")
