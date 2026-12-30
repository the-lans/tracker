"""
Удаление образов по подтверждённому периоду неиспользования, задача #102.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import sqlalchemy as sa
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.app_logs import write_app_log
from app_logging.config import get_logger
from db.models.docker_images import DockerImageState
from db.models.enums import AppLogLevel
from db.models.periodic import DEFAULT_IMAGE_RETENTION_DAYS, PeriodicTask
from services.docker_image_inventory import DockerImages
from services.docker_image_protection import (
    active_run_projects,
    protected_references,
    purge_profile_staging,
)

CLEANUP_TASK = "purge_unused_docker_images"
NANOSECONDS_PER_SECOND = 1_000_000_000
NANOSECONDS_PER_MICROSECOND = 1000
# Транзакционная блокировка общая для наблюдения и удаления.
_IMAGE_LOCK = 0x494D41474553
logger = get_logger("docker_image_cleanup")


class Observation(BaseModel):
    cursor: str | None = None
    observed_at: AwareDatetime | None = None
    unused_since: dict[str, AwareDatetime | None] = Field(default_factory=dict)
    references: dict[str, str] = Field(default_factory=dict)


class CleanupResult(BaseModel):
    deleted: dict[str, list[str]] = Field(default_factory=dict)
    reclaimed_bytes: int | None = 0
    errors: dict[str, str] = Field(default_factory=dict)
    image_layers_delta_bytes: int | None = None
    history_reset: bool = False

    def summary(self) -> str:
        space = (
            f"{self.reclaimed_bytes} байт"
            if self.reclaimed_bytes is not None
            else "не удалось измерить"
        )
        lines = [
            f"Подтверждённо удалено образов: {len(self.deleted)}. "
            f"Фактически освобождено: {space}. Ошибок: {len(self.errors)}."
        ]
        if self.reclaimed_bytes is None:
            lines.append(
                "Docker API не сообщает достоверное освобождение диска: "
                "общие слои и кеш могут сохраняться."
            )
        if self.image_layers_delta_bytes is not None:
            lines.append(
                f"Изменение объёма образов Docker (до − после): "
                f"{self.image_layers_delta_bytes} байт (не освобождение диска)."
            )
        if self.history_reset:
            lines.append("История использования неполная: начат новый отсчёт срока хранения.")
        for image_id, tags in self.deleted.items():
            lines.append(f"Удалён: {', '.join(tags) or 'без тегов'} ({image_id})")
        for image_id, error in self.errors.items():
            lines.append(f"Не удалён: {image_id}: {error}")
        return "\n".join(lines)


def event_key(event: dict[str, Any]) -> str:
    return json.dumps(
        [
            event.get("timeNano"),
            event.get("Type"),
            event.get("Action"),
            event.get("Actor", {}).get("ID"),
        ],
        sort_keys=True,
    )


def _reference_key(reference: str) -> str:
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if reference.startswith(prefix):
            reference = reference.removeprefix(prefix)
            break
    if reference.startswith("library/"):
        reference = reference.removeprefix("library/")
    if "@" not in reference and ":" not in reference.rsplit("/", 1)[-1]:
        reference += ":latest"
    return reference


def _reference_ids(reference: str | None, *mappings: dict[str, str]) -> set[str]:
    if not reference:
        return set()
    result = {
        mapping[key]
        for mapping in mappings
        for key in (reference, _reference_key(reference))
        if key in mapping
    }
    prefix = reference.removeprefix("sha256:")
    if re.fullmatch(r"[a-f0-9]{4,64}", prefix):
        result.update(
            image_id
            for mapping in mappings
            for image_id in mapping.values()
            if image_id.removeprefix("sha256:").startswith(prefix)
        )
    return result


def observe(
    previous: Observation,
    *,
    images: list[dict[str, Any]],
    containers: list[dict[str, Any]],
    events: list[dict[str, Any]],
    now: datetime,
) -> tuple[Observation, bool]:
    """
    Курсор в общем буфере доказывает, что события между опросами не потеряны.
    """
    keys = [event_key(event) for event in events]
    complete = previous.cursor is not None and previous.cursor in keys
    new_events = (
        events[keys.index(previous.cursor) + 1 :]
        if previous.cursor is not None and previous.cursor in keys
        else events
    )
    names = {
        _reference_key(reference): image["Id"]
        for image in images
        for reference in [
            image["Id"],
            *(image.get("RepoTags") or []),
            *(image.get("RepoDigests") or []),
        ]
    }
    # Docker принимает как alpine:latest, так и alpine, а также ID без sha256:.
    names.update(
        {
            key.removesuffix(":latest"): value
            for key, value in list(names.items())
            if key.endswith(":latest")
        }
    )
    names.update(
        {
            key.removeprefix("sha256:"): value
            for key, value in list(names.items())
            if key.startswith("sha256:")
        }
    )
    reset_ids: set[str] = set()
    for event in new_events:
        if event.get("Type") != "image" or event.get("Action") not in {
            "tag",
            "untag",
            "pull",
            "load",
            "import",
        }:
            continue
        actor = event.get("Actor", {})
        refs = [actor.get("ID"), actor.get("Attributes", {}).get("name")]
        matched = set().union(*(_reference_ids(ref, names, previous.references) for ref in refs))
        if matched:
            reset_ids.update(matched)
        elif event.get("Action") != "untag":
            complete = False
    active = {container["ImageID"] for container in containers}
    touched: dict[str, datetime] = {}
    for event in new_events:
        if event.get("Type") != "container":
            continue
        reference = event.get("Actor", {}).get("Attributes", {}).get("image")
        if not reference:
            complete = False
            continue
        image_ids = _reference_ids(reference, names, previous.references)
        if not image_ids:
            # Неизвестный алиас мог ссылаться на любой из ещё существующих ID.
            complete = False
            continue
        seconds, nanos = divmod(int(event.get("timeNano", 0)), NANOSECONDS_PER_SECOND)
        used_at = datetime.fromtimestamp(seconds, UTC) + timedelta(
            microseconds=(nanos + NANOSECONDS_PER_MICROSECOND - 1) // NANOSECONDS_PER_MICROSECOND
        )
        for image_id in image_ids:
            touched[image_id] = max(
                touched.get(image_id, datetime.min.replace(tzinfo=UTC)),
                used_at,
            )
    unused: dict[str, datetime | None] = {}
    for image in images:
        image_id = image["Id"]
        if image_id in active:
            unused[image_id] = None
        elif not complete or image_id in reset_ids or previous.unused_since.get(image_id) is None:
            unused[image_id] = now
        else:
            unused[image_id] = max(
                previous.unused_since[image_id] or now,
                touched.get(image_id, datetime.min.replace(tzinfo=UTC)),
            )
    return Observation(
        cursor=keys[-1] if keys else None, observed_at=now, unused_since=unused, references=names
    ), not complete


async def _locked(db: AsyncSession, *, wait: bool = False) -> bool:
    if wait:
        await db.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": _IMAGE_LOCK})
        return True
    return bool(
        await db.scalar(sa.text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _IMAGE_LOCK})
    )


async def _observe(
    db: AsyncSession, docker: DockerImages, *, now: datetime
) -> tuple[Observation, list[dict[str, Any]], bool]:
    info = await docker.get("/info")
    engine_id = str(info["ID"])
    state = await db.get(DockerImageState, engine_id)
    previous = Observation.model_validate(state.payload) if state else Observation()
    events = await docker.events()
    images = await docker.get("/images/json?all=1")
    containers = await docker.get("/containers/json?all=1")
    observation, reset = observe(
        previous, images=images, containers=containers, events=events, now=now
    )
    if state is None:
        state = DockerImageState(engine_id=engine_id, payload={})
        db.add(state)
    state.payload = observation.model_dump(mode="json")
    # Смена движка не должна оставлять бесконечную историю старых хостов.
    await db.execute(sa.delete(DockerImageState).where(DockerImageState.engine_id != engine_id))
    if reset:
        logger.warning("docker_image_history_reset", engine_id=engine_id)
    return observation, images, reset


async def observe_docker_images(db: AsyncSession) -> None:
    if not await _locked(db):
        return
    async with DockerImages() as docker:
        await _observe(db, docker, now=datetime.now(UTC))
    await db.commit()


async def cleanup_docker_images(db: AsyncSession, *, now: datetime | None = None) -> CleanupResult:
    """
    Тело полного запуска; его владельца защищает обёртка tasks.periodic.
    """
    result = CleanupResult()
    task = await db.scalar(sa.select(PeriodicTask).where(PeriodicTask.name == CLEANUP_TASK))
    retention_days = task.image_retention_days if task else DEFAULT_IMAGE_RETENTION_DAYS
    try:
        await purge_profile_staging()
        references = await protected_references(db)
        active_projects = await active_run_projects(db)
        # Git/Compose не задерживают короткие наблюдения использования.
        await _locked(db, wait=True)
        async with DockerImages() as docker:
            observation, images, result.history_reset = await _observe(
                db, docker, now=now or datetime.now(UTC)
            )
            protected = {
                image_id
                for reference in references
                if (image_id := await docker.resolve(reference)) is not None
            }
            # Compose строит без явного image имя с динамическим project ID.
            # Сохраняем их для активных прогонов, без бессрочного хранения старых.
            protected.update(
                image["Id"]
                for image in images
                if (image.get("Labels") or {}).get("com.docker.compose.project", "")
                in active_projects
            )
            cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
            candidates = [
                image
                for image in images
                if image["Id"] not in protected
                and (since := observation.unused_since.get(image["Id"])) is not None
                and since <= cutoff
            ]
            if candidates:
                before = int((await docker.get("/system/df"))["LayersSize"])
                result.reclaimed_bytes = None
                for image in candidates:
                    image_id = image["Id"]
                    # Сбор зависимостей и /system/df могут занять время: образ
                    # мог успеть использоваться и освободиться снова.
                    current, _, reset = await _observe(db, docker, now=now or datetime.now(UTC))
                    result.history_reset = result.history_reset or reset
                    since = current.unused_since.get(image_id)
                    if since is None or since > cutoff:
                        continue
                    # Любой контейнер, включая остановленный, защищает образ.
                    containers = await docker.get("/containers/json?all=1")
                    if any(container["ImageID"] == image_id for container in containers):
                        continue
                    try:
                        # Удаляем по ID, не по изменяемому тегу; Docker атомарно
                        # откажет при использовании или нескольких ссылках.
                        await docker.remove(image_id)
                    except httpx.HTTPStatusError as exc:
                        result.errors[image_id] = f"Docker HTTP {exc.response.status_code}"
                    else:
                        result.deleted[image_id] = image.get("RepoTags") or []
                after = int((await docker.get("/system/df"))["LayersSize"])
                result.image_layers_delta_bytes = before - after
                result.reclaimed_bytes = None if result.deleted or result.errors else 0
    except Exception as exc:
        if task:
            task.last_result = (
                result.summary()
                + "\nОчистка прервана: "
                + (
                    str(exc)
                    if str(exc).startswith("Не удалось определить защищённые образы")
                    else type(exc).__name__
                )
                + ". Образы сохранены."
            )
        await db.commit()
        raise
    if task:
        task.last_result = result.summary()
    await db.commit()
    await write_app_log(
        level=AppLogLevel.INFO if not result.errors else AppLogLevel.ERROR,
        source=f"periodic.{CLEANUP_TASK}",
        message=result.summary(),
        context={},
    )
    if result.errors:
        raise RuntimeError(
            f"Docker отказал в удалении {len(result.errors)} образов; частичный результат сохранён"
        )
    return result
