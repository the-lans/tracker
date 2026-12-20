"""
Внутренние файлы чата и подготовка вложений; отправки в Slack здесь нет.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Callable
from contextvars import copy_context
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import sqlalchemy as sa
from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat
from services.errors import ConflictError, NotFoundError, ValidationError
from services.slack_events import chat_artifact_dir
from services.task_artifacts import max_upload_bytes, resolve_inside

MAX_ATTACHMENTS = 10
MAX_UPLOAD_BYTES = 100 * 1024**2
UPLOAD_CHUNK_BYTES = 1024**2
MAX_FILENAME_BYTES = 180
MAX_SUFFIX_BYTES = 32
UPLOAD_DIRECTORY = "output/uploads"
SENT_DIRECTORY = "sent"


async def _file_io[T](operation: Callable[[], T]) -> T:
    """
    Отмена ждёт поток, чтобы транзакция не освободила блокировку раньше файлового I/O.
    """
    copying: asyncio.Future[T] = asyncio.get_running_loop().run_in_executor(
        None, copy_context().run, operation
    )
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(copying)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
            if copying.cancelled():
                raise cancellation
        except Exception:
            # Не заменяем исходную отмену ошибкой завершающейся файловой операции.
            if cancellation is not None:
                raise cancellation from None
            raise
        else:
            if cancellation is not None:
                raise cancellation
            return result


async def freeze_attachments(chat_id: uuid.UUID, paths: list[str]) -> list[tuple[str, bytes]]:
    if not paths:
        return []
    return await _file_io(lambda: _freeze_attachments(chat_id, paths))


def _freeze_attachments(chat_id: uuid.UUID, paths: list[str]) -> list[tuple[str, bytes]]:
    files: list[tuple[str, bytes]] = []
    total = 0
    for path in paths:
        target = output_file(chat_id, path)
        with target.open("rb") as stream:
            data = stream.read(MAX_UPLOAD_BYTES - total + 1)
        total += len(data)
        if total > MAX_UPLOAD_BYTES:
            raise ValidationError("Общий размер вложений превышает 100 МиБ")
        if not data:
            raise ValidationError("Пустой файл нельзя отправить")
        files.append((target.name, data))
    return files


async def snapshot_attachments(
    chat_id: uuid.UUID, message_id: uuid.UUID, files: list[tuple[str, bytes]]
) -> list[dict[str, str]]:
    if not files:
        return []
    return await _file_io(lambda: _snapshot_attachments(chat_id, message_id, files))


def _snapshot_attachments(
    chat_id: uuid.UUID, message_id: uuid.UUID, files: list[tuple[str, bytes]]
) -> list[dict[str, str]]:
    """
    История хранит отправленные байты отдельно от изменяемого output/.
    """
    if not files:
        return []
    root = chat_artifact_dir(chat_id)
    if root.is_symlink() or (root / SENT_DIRECTORY).is_symlink():
        raise ValidationError("Недопустимый каталог файлов")
    directory = root / SENT_DIRECTORY / str(message_id)
    directory.mkdir(parents=True, exist_ok=False)
    attachments: list[dict[str, str]] = []
    for index, (name, data) in enumerate(files):
        target = directory / str(index) / name
        target.parent.mkdir()
        with target.open("xb") as stream:
            stream.write(data)
        attachments.append(
            {"path": target.relative_to(root).as_posix(), "name": name, "status": "available"}
        )
    return attachments


def output_file(chat_id: uuid.UUID, path: str) -> Path:
    if not path.startswith("output/") or any(part.startswith(".") for part in Path(path).parts):
        raise ValidationError("Выберите файл из «Файлы ответа»")
    root = chat_artifact_dir(chat_id)
    target = resolve_inside(root, path)
    current = root
    for part in Path(path).parts:
        current = current / part
        if current.is_symlink():
            raise ValidationError("Символические ссылки нельзя прикреплять")
    if not target.is_file():
        raise NotFoundError("Файл ответа не найден")
    if target.stat().st_size > MAX_UPLOAD_BYTES:
        raise ValidationError("Размер файла превышает 100 МиБ")
    return target


async def locked_chat(db: AsyncSession, user_id: uuid.UUID, chat_id: uuid.UUID) -> Chat:
    chat = await db.scalar(
        sa.select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if chat is None:
        raise NotFoundError("Чат не найден")
    if chat.delivery_status in ("sending", "unknown"):
        raise ConflictError("Сначала завершите текущую отправку")
    return chat


async def select_attachments(
    *,
    db: AsyncSession,
    user_id: uuid.UUID,
    chat_id: uuid.UUID,
    target: Literal["prompt", "draft"],
    paths: list[str],
    remove: bool = False,
    generation_id: uuid.UUID | None = None,
) -> Chat:
    chat = await locked_chat(db, user_id, chat_id)
    if generation_id is not None and (
        chat.generation_id != generation_id or chat.generation_status != "running"
    ):
        raise ConflictError("Генерация больше не активна")
    field = f"{target}_attachments"
    current: list[str] = getattr(chat, field) or []
    if remove:
        selected = [path for path in current if path not in paths]
    else:
        for path in paths:
            output_file(chat_id, path)
        selected = list(dict.fromkeys([*current, *paths]))
    if len(selected) > MAX_ATTACHMENTS:
        raise ValidationError("Можно прикрепить не больше 10 файлов")
    if (
        not remove
        and sum(output_file(chat_id, path).stat().st_size for path in selected) > MAX_UPLOAD_BYTES
    ):
        raise ValidationError("Общий размер вложений превышает 100 МиБ")
    setattr(chat, field, selected)
    await db.commit()
    await db.refresh(chat)
    return chat


async def upload_file(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    chat_id: uuid.UUID,
    upload: UploadFile,
    attach_to_prompt: bool,
) -> dict[str, str]:
    await locked_chat(db, user_id, chat_id)
    await db.commit()
    name = upload_name(upload.filename)
    relative = f"{UPLOAD_DIRECTORY}/{uuid.uuid4()}/{name}"
    root = chat_artifact_dir(chat_id)
    target = resolve_inside(root, relative)
    if (
        root.is_symlink()
        or (root / "output").is_symlink()
        or (root / UPLOAD_DIRECTORY).is_symlink()
    ):
        raise ValidationError("Недопустимый каталог файлов")
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(".upload.part")
    limit = min(MAX_UPLOAD_BYTES, max_upload_bytes())
    try:
        await write_upload(upload=upload, pending=pending, limit=limit)
        os.replace(pending, target)
        if attach_to_prompt:
            await select_attachments(
                db=db, user_id=user_id, chat_id=chat_id, target="prompt", paths=[relative]
            )
        else:
            chat = await locked_chat(db, user_id, chat_id)
            chat.updated_at = datetime.now(UTC)
            await db.commit()
    except BaseException:
        pending.unlink(missing_ok=True)
        # После rename файл уже принадлежит скоупу чата. Commit мог пройти,
        # даже если следующий refresh или ответ БД завершились ошибкой.
        raise
    finally:
        await upload.close()
    return {"path": relative, "name": name}


def upload_name(filename: str | None) -> str:
    name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", filename or "file")
    suffix = Path(name).suffix
    if len(suffix.encode("utf-8")) > MAX_SUFFIX_BYTES:
        suffix = ""
    stem = name[: -len(suffix)] if suffix else name
    return (
        stem.encode("utf-8")[: MAX_FILENAME_BYTES - len(suffix.encode("utf-8"))].decode(
            "utf-8", errors="ignore"
        )
        + suffix
    ).strip(". ") or "file"


async def write_upload(*, upload: UploadFile, pending: Path, limit: int) -> None:
    size = 0
    with pending.open("xb") as stream:
        while chunk := await upload.read(UPLOAD_CHUNK_BYTES):
            size += len(chunk)
            if size > limit:
                raise ValidationError(f"Размер файла превышает {limit // UPLOAD_CHUNK_BYTES} МиБ")
            stream.write(chunk)
    if size == 0:
        raise ValidationError("Пустой файл нельзя прикрепить")
