"""API личных чатов."""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_current_user
from app_logging.config import get_logger
from db.models.chats import Chat, ChatMessage
from db.models.users import User
from db.session import get_session
from services import chats
from services.chat_generation import queue_generation
from services.errors import NotFoundError, ValidationError
from services.slack_delivery import resolve_delivery, send_slack_draft
from services.slack_events import chat_artifact_dir
from services.task_artifacts import resolve_inside

router = APIRouter(prefix="/chats", tags=["chats"])
logger = get_logger("chats_api")
Db = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]


class ChatResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    title: str
    draft: str
    created_at: datetime
    updated_at: datetime
    slack_team_id: str | None
    slack_channel_id: str | None
    slack_thread_ts: str | None
    generation_status: str
    generation_error: str | None
    generation_next_attempt_at: datetime | None
    repository_versions: list[dict[str, str]]
    delivery_status: str | None
    delivery_error: str | None


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    content: str
    author: str
    created_at: datetime
    attachments: list[dict[str, str]]
    deleted: bool


class OutputFileResponse(BaseModel):
    path: str
    name: str


class CreateChat(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class DraftRequest(BaseModel):
    draft: str = Field(max_length=100000)


class ResolveDeliveryRequest(BaseModel):
    was_sent: bool


class GenerateRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=100000)


class LocalMessageRequest(BaseModel):
    author: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=100000)


@router.get("", response_model=list[ChatResponse])
async def list_chats(db: Db, user: CurrentUser, search: str = "") -> list[Chat]:
    return await chats.list_chats(db, user=user, search=search)


@router.post("", response_model=ChatResponse, status_code=201)
async def create_chat(body: CreateChat, db: Db, user: CurrentUser) -> Chat:
    title = body.title.strip()
    if not title:
        raise ValidationError("Название чата не может быть пустым")
    return await chats.create_chat(db, user=user, title=title)


@router.get("/{chat_id}", response_model=ChatResponse)
async def get_chat(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> Chat:
    return await chats.get_chat(db, user=user, chat_id=chat_id)


@router.get("/{chat_id}/messages", response_model=list[MessageResponse])
async def list_messages(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> list[ChatMessage]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return await chats.list_messages(db, chat=chat)


@router.post("/{chat_id}/messages", response_model=MessageResponse, status_code=201)
async def add_local_message(
    chat_id: uuid.UUID, body: LocalMessageRequest, db: Db, user: CurrentUser
) -> ChatMessage:
    author, content = body.author.strip(), body.content.strip()
    if not author or not content:
        raise ValidationError("Укажите автора и текст сообщения")
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return await chats.add_local_message(db, chat=chat, author=author, content=content)


@router.get("/{chat_id}/files")
async def get_chat_file(chat_id: uuid.UUID, path: str, db: Db, user: CurrentUser) -> FileResponse:
    await chats.get_chat(db, user=user, chat_id=chat_id)
    if not path.startswith(("slack/", "output/")):
        raise NotFoundError("Файл чата не найден")
    target = resolve_inside(chat_artifact_dir(chat_id), path)
    if not target.is_file():
        raise NotFoundError("Файл чата не найден")
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


@router.get("/{chat_id}/outputs", response_model=list[OutputFileResponse])
async def list_chat_outputs(
    chat_id: uuid.UUID, db: Db, user: CurrentUser
) -> list[OutputFileResponse]:
    await chats.get_chat(db, user=user, chat_id=chat_id)
    root = chat_artifact_dir(chat_id) / "output"
    if root.is_symlink() or not root.is_dir():
        return []
    files: list[OutputFileResponse] = []
    for directory, subdirs, names in os.walk(root, followlinks=False):
        base = Path(directory)
        subdirs[:] = [name for name in subdirs if not (base / name).is_symlink()]
        for name in names:
            file = base / name
            if file.is_symlink() or not file.is_file():
                continue
            relative = file.relative_to(root).as_posix()
            files.append(OutputFileResponse(path=f"output/{relative}", name=relative))
    return sorted(files, key=lambda item: item.name)


@router.put("/{chat_id}/draft", response_model=ChatResponse)
async def save_draft(chat_id: uuid.UUID, body: DraftRequest, db: Db, user: CurrentUser) -> Chat:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return await chats.save_draft(db, chat=chat, draft=body.draft)


@router.post("/{chat_id}/generate", response_model=ChatResponse, status_code=202)
async def generate(chat_id: uuid.UUID, body: GenerateRequest, db: Db, user: CurrentUser) -> Chat:
    chat = await queue_generation(db, user=user, chat_id=chat_id, prompt=body.prompt)
    from tasks.chat_generation import generate_chat_reply

    try:
        generate_chat_reply.delay(str(chat.id), str(chat.generation_id))
    except Exception:
        # Периодическое восстановление найдёт сохранённое состояние queued.
        logger.exception("chat_generation_enqueue_failed", chat_id=str(chat.id))
    return chat


@router.post("/{chat_id}/send", response_model=MessageResponse)
async def send_draft(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> ChatMessage:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    if chat.slack_team_id is not None:
        return await send_slack_draft(db, user=user, chat_id=chat_id)
    message = await chats.send_draft(db, user=user, chat=chat)
    if message is None:
        raise ValidationError("Черновик пуст")
    return message


@router.post("/{chat_id}/delivery/resolve", response_model=ChatResponse)
async def resolve_unknown_delivery(
    chat_id: uuid.UUID, body: ResolveDeliveryRequest, db: Db, user: CurrentUser
) -> Chat:
    return await resolve_delivery(db, user=user, chat_id=chat_id, was_sent=body.was_sent)
