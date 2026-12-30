"""
Локальные базовые образы для ограниченного BuildKit без собственного Dockerfile-парсера.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from services.errors import ValidationError

DockerCommand = Callable[..., Awaitable[str]]
CopyCommand = Callable[[list[str]], Awaitable[str]]
_INLINE_DOCKERFILE = "inline.Dockerfile"
_LOCAL_IMAGES_DIRECTORY = "local-images"
_OCI_INDEX_FILENAME = "index.json"
_MAX_ARGUMENT_DEPTH = 32
_MAX_ARGUMENT_LENGTH = 65536
_VARIABLE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?-|:?\+)([^{}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)
_AUTOMATIC_ARGUMENT = re.compile(r"\$\{?(?:BUILD|TARGET)(?:PLATFORM|OS|ARCH|VARIANT)\b")


def expand_build_args(value: str, args: dict[str, str]) -> str:
    """
    Стандартные подстановки FROM: переменная, значение по умолчанию и альтернатива.
    """

    def replace(match: re.Match[str]) -> str:
        name, operator, alternate, simple = match.groups()
        found = args.get(name or simple)
        present = found is not None and (not (operator or "").startswith(":") or found != "")
        if operator and operator.endswith("-"):
            return (found or "") if present else (alternate or "")
        if operator and operator.endswith("+"):
            return (alternate or "") if present else ""
        return found or ""

    # Защищаем уже подставленные значения: Docker не раскрывает их повторно.
    replacements: list[str] = []

    def protect(match: re.Match[str]) -> str:
        replacements.append(replace(match))
        return f"\x00{len(replacements) - 1}\x00"

    if "\x00" in value or any("\x00" in item for item in args.values()):
        raise ValidationError("Недопустимый символ в аргументах сборки")
    for _ in range(_MAX_ARGUMENT_DEPTH):
        expanded = _VARIABLE.sub(protect, value)
        if expanded == value:
            break
        value = expanded
    else:
        raise ValidationError("Слишком глубокая вложенность аргументов сборки")
    for index in reversed(range(len(replacements))):
        value = value.replace(f"\x00{index}\x00", replacements[index])
        if len(value) > _MAX_ARGUMENT_LENGTH:
            raise ValidationError("Слишком длинное значение аргумента сборки")
    return value


async def _build_metadata(
    build: dict[str, Any],
    directory: Path,
    docker: DockerCommand,
    builder: str = "default",
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    context = Path(build["context"])
    if "dockerfile_inline" in build:
        dockerfile = directory / _INLINE_DOCKERFILE
        dockerfile.write_text(build["dockerfile_inline"])
    else:
        dockerfile = context / build.get("dockerfile", "Dockerfile")
    command = ["buildx", "build", "--builder", builder, "--file", str(dockerfile)]
    supplied = {
        key: str(value) for key, value in build.get("args", {}).items() if value is not None
    }
    for key, value in supplied.items():
        command.extend(["--build-arg", f"{key}={value}"])
    target = ["--target", build["target"]] if build.get("target") else []
    # Метаданные содержат исходник Dockerfile в base64: не пишем их в журнал команды.
    targets = json.loads(
        await docker(*command, "--call=targets,format=json", "--quiet", str(context))
    )
    outline = json.loads(
        await docker(*command, *target, "--call=outline,format=json", "--quiet", str(context))
    )
    arguments = {
        item["name"]: str(item["value"])
        for item in outline.get("args", [])
        if item.get("value") is not None
    }
    return targets.get("targets", []), arguments


async def _automatic_arguments(service: dict[str, Any], docker: DockerCommand) -> dict[str, str]:
    server = json.loads(await docker("version", "--format", "{{json .Server}}"))
    build_os, build_arch = server["Os"], server["Arch"]
    platform = service.get("platform") or next(
        iter(service["build"].get("platforms", [])),
        f"{build_os}/{build_arch}",
    )
    parts = platform.split("/")
    return {
        "BUILDPLATFORM": f"{build_os}/{build_arch}",
        "BUILDOS": build_os,
        "BUILDARCH": build_arch,
        "BUILDVARIANT": "",
        "TARGETPLATFORM": platform,
        "TARGETOS": parts[0],
        "TARGETARCH": parts[1],
        "TARGETVARIANT": parts[2] if len(parts) > 2 else "",
    }


async def _local_image(
    reference: str,
    platform: str | None,
    docker: DockerCommand,
) -> dict[str, Any] | None:
    try:
        info: dict[str, Any] = json.loads(await docker("image", "inspect", reference))[0]
    except RuntimeError as exc:
        if "no such image" in str(exc).lower() or "no such object" in str(exc).lower():
            return None  # Удалённый образ BuildKit скачает обычным способом.
        raise
    if platform:
        parts = platform.split("/")
        if parts[:2] != [info["Os"], info["Architecture"]]:
            return None
        if len(parts) > 2 and parts[2] != info.get("Variant", ""):
            return None
    return info


async def _export_local_image(
    image_id: str,
    directory: Path,
    copy: CopyCommand,
) -> str:
    layout = directory / _LOCAL_IMAGES_DIRECTORY / image_id.removeprefix("sha256:")
    layout.parent.mkdir(parents=True, exist_ok=True)
    await copy(
        [
            "skopeo",
            "copy",
            *(
                ["--src-daemon-host", os.environ["DOCKER_HOST"]]
                if os.environ.get("DOCKER_HOST")
                else []
            ),
            "--format",
            "oci",
            f"docker-daemon:{image_id}",
            f"oci:{layout}",
        ]
    )
    index = json.loads((layout / _OCI_INDEX_FILENAME).read_text())
    manifests = index.get("manifests", [])
    if len(manifests) != 1:
        raise ValidationError("Неоднозначный локальный базовый образ")
    return f"oci-layout://{layout}@{manifests[0]['digest']}"


async def prepare_local_base_images(
    config: dict[str, Any],
    directory: Path,
    docker: DockerCommand,
    copy: CopyCommand,
    *,
    builder: str = "default",
) -> None:
    """
    Docker разбирает Dockerfile; Skopeo сохраняет только используемые локальные образы в OCI.
    """
    exported: dict[str, str] = {}
    for service in config["services"].values():
        build = service.get("build")
        if not build or build.get("pull"):
            continue
        bases, arguments = await _build_metadata(build, directory, docker, builder)
        if any(
            _AUTOMATIC_ARGUMENT.search(item.get(field, ""))
            for item in bases
            for field in ("base", "platform")
        ):
            for key, value in (await _automatic_arguments(service, docker)).items():
                arguments.setdefault(key, value)
        stages: set[str] = set()
        for item in bases:
            reference = expand_build_args(item.get("base", ""), arguments)
            is_stage = reference.lower() in stages
            stages.add(item.get("name", "").lower())
            if not reference or "$" in reference or is_stage or reference.lower() == "scratch":
                continue
            if reference in build.get("additional_contexts", {}):
                continue  # Явный контекст репозитория важнее локального image store.
            platform = (
                item.get("platform")
                or service.get("platform")
                or next(iter(build.get("platforms", [])), None)
            )
            if platform:
                platform = expand_build_args(platform, arguments)
            info = await _local_image(reference, platform, docker)
            if info is None:
                continue
            image_id = info["Id"]
            if image_id not in exported:
                exported[image_id] = await _export_local_image(image_id, directory, copy)
            build.setdefault("additional_contexts", {})[reference] = exported[image_id]
