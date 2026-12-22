"""API личных чатов."""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_current_user
from api.tasks.commands import CommandResponse
from app_logging.config import get_logger
from db.models.chats import Chat, ChatMessage, SlackConnection, SlackMetadata
from db.models.users import User
from db.session import get_session
from services import chats
from services.chat_activity import read_chat_activity
from services.chat_files import MAX_ATTACHMENTS, select_attachments, upload_file
from services.chat_followups import queue_followup
from services.chat_generation import queue_generation
from services.chat_generation_control import request_stop
from services.chat_history_policy import history_window
from services.chat_prompts import chat_commands, chat_variables, render_chat_prompt
from services.chat_read_state import expired_unread_at, mark_read
from services.chat_titles import MAX_CHAT_TITLE_LENGTH, short_chat_title
from services.errors import NotFoundError, ValidationError
from services.slack_delivery import resolve_delivery, send_slack_draft
from services.slack_events import chat_artifact_dir
from services.slack_metadata import display_mentions, mentioned_user_ids, message_text_parts
from services.task_artifacts import resolve_inside
from services.token_usage_types import TokenUsageSummary, with_text_cost

router = APIRouter(prefix="/chats", tags=["chats"])
logger = get_logger("chats_api")
_COMPOSER_TEXT_MAX_LENGTH = 100000
_IMAGE_PREVIEW_MAX_BYTES = 25 * 1024 * 1024
# Только растровые изображения: SVG и HTML всегда скачиваются как файлы.
_IMAGE_PREVIEW_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
}
Db = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]


class ChatResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    title: str = Field(max_length=MAX_CHAT_TITLE_LENGTH)
    last_message_at: datetime | None = None
    response_completed_at: datetime | None = None
    unread_at: datetime | None = None
    read_at: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def unread(self) -> bool:
        return self.unread_at is not None and (
            self.read_at is None or self.unread_at > self.read_at
        )

    hidden: bool = False
    hidden_at: datetime | None = None
    context_started_at: datetime | None = None
    draft: str
    prompt_attachments: list[str] = Field(default_factory=list)
    draft_attachments: list[str] = Field(default_factory=list)
    reply_prompt: str = ""
    created_at: datetime
    updated_at: datetime
    slack_team_id: str | None
    slack_channel_id: str | None
    slack_thread_ts: str | None
    generation_id: uuid.UUID | None = None
    generation_status: str
    generation_mode: str = "draft"
    generation_error: str | None
    generation_next_attempt_at: datetime | None
    llm_account_id: uuid.UUID | None = None
    repository_versions: list[dict[str, str]]
    delivery_status: str | None
    delivery_error: str | None

    @field_validator("title", mode="before")
    @classmethod
    def limit_title(cls, value: object) -> object:
        # Сохранённые названия прежних версий нормализуются без изменения данных в GET.
        return short_chat_title(value) if isinstance(value, str) else value


class ReactionResponse(BaseModel):
    name: str
    count: int
    image_url: str | None = None
    emoji_name: str | None = None


class MessageTextPart(BaseModel):
    text: str
    user_id: str | None = None
    is_self: bool = False


class MessageResponse(BaseModel):
    token_usage: TokenUsageSummary | None = None
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    content: str
    author: str
    author_name: str | None = None
    author_avatar_url: str | None = None
    content_parts: list[MessageTextPart] = Field(default_factory=list)
    parent_generation_id: uuid.UUID | None = None
    local_prompt: str | None = None
    local_status: str | None = None
    local_error: str | None = None
    rendered_prompt: str | None = None
    created_at: datetime
    received_at: datetime
    attachments: list[dict[str, str]]
    deleted: bool
    reactions: list[ReactionResponse] = Field(default_factory=list)
    emoji: list[ReactionResponse] = Field(default_factory=list)

    @model_validator(mode="after")
    def estimate_legacy_cost(self) -> MessageResponse:
        if self.local_prompt is not None:
            self.token_usage = with_text_cost(
                self.token_usage, self.rendered_prompt or self.local_prompt, self.content
            )
        return self


class MessagePageResponse(BaseModel):
    items: list[MessageResponse]
    older_cursor: str | None
    has_more: bool
    refreshed: list[MessageResponse] = Field(default_factory=list)
    removed_ids: list[uuid.UUID] = Field(default_factory=list)
    history_days: int | None = None
    history_cutoff: datetime | None = None
    expired_unread_at: datetime | None = None


class OutputFileResponse(BaseModel):
    path: str
    name: str


class AttachFilesRequest(BaseModel):
    target: Literal["prompt", "draft"]
    paths: list[str] = Field(max_length=MAX_ATTACHMENTS)
    remove: bool = False


class CreateChat(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class DraftRequest(BaseModel):
    draft: str | None = Field(default=None, max_length=_COMPOSER_TEXT_MAX_LENGTH)
    prompt: str | None = Field(default=None, max_length=_COMPOSER_TEXT_MAX_LENGTH)
    expected_draft: str | None = Field(default=None, max_length=_COMPOSER_TEXT_MAX_LENGTH)
    expected_prompt: str | None = Field(default=None, max_length=_COMPOSER_TEXT_MAX_LENGTH)

    @model_validator(mode="after")
    def has_changes(self) -> DraftRequest:
        if self.draft is None and self.prompt is None:
            raise ValueError("Укажите черновик или промпт")
        return self


class ResolveDeliveryRequest(BaseModel):
    was_sent: bool


class GenerateRequest(BaseModel):
    mode: Literal["draft", "discussion"] = "draft"
    prompt: str = Field(default="", max_length=_COMPOSER_TEXT_MAX_LENGTH)


class LocalMessageRequest(BaseModel):
    author: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=_COMPOSER_TEXT_MAX_LENGTH)


@router.get("", response_model=list[ChatResponse])
async def list_chats(
    db: Db, user: CurrentUser, search: str = "", include_hidden: bool = False
) -> list[ChatResponse]:
    items = await chats.list_chats(db, user=user, search=search, include_hidden=include_hidden)
    timestamps = await chats.last_message_times(db, items)
    return [
        ChatResponse.model_validate(chat).model_copy(
            update={"last_message_at": timestamps[chat.id]}
        )
        for chat in items
        # Уборщик мог удалить чат после первой выборки списка.
        if chat.id in timestamps
    ]


@router.post("", response_model=ChatResponse, status_code=201)
async def create_chat(body: CreateChat, db: Db, user: CurrentUser) -> Chat:
    title = body.title.strip()
    if not title:
        raise ValidationError("Название чата не может быть пустым")
    return await chats.create_chat(db, user=user, title=title)


@router.get("/unread-count", response_model=dict[str, int])
async def unread_chat_count(db: Db, user: CurrentUser) -> dict[str, int]:
    return {"count": await chats.unread_count(db, user=user)}


@router.get("/{chat_id}", response_model=ChatResponse)
async def get_chat(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> Chat:
    return await chats.get_chat(db, user=user, chat_id=chat_id)


class ReadRequest(BaseModel):
    at: datetime

    @field_validator("at")
    @classmethod
    def aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Требуется время с часовым поясом")
        return value


@router.post("/{chat_id}/read", status_code=204)
async def mark_chat_read(chat_id: uuid.UUID, body: ReadRequest, db: Db, user: CurrentUser) -> None:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    await mark_read(db, chat, body.at)


@router.get("/{chat_id}/activity/{generation_id}")
async def chat_activity(
    chat_id: uuid.UUID,
    generation_id: uuid.UUID,
    db: Db,
    user: CurrentUser,
    after: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, object]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return await read_chat_activity(db, chat=chat, generation_id=generation_id, after=after)


class ChatGenerationResult(BaseModel):
    content: str
    draft: str


@router.get("/{chat_id}/generations/{generation_id}/result", response_model=ChatGenerationResult)
async def chat_generation_result(
    chat_id: uuid.UUID, generation_id: uuid.UUID, db: Db, user: CurrentUser
) -> ChatGenerationResult:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    _, cutoff = await history_window(db, chat)
    row = await db.scalar(
        sa.select(ChatMessage)
        .where(
            ChatMessage.chat_id == chat_id,
            sa.or_(
                ChatMessage.id == generation_id, ChatMessage.parent_generation_id == generation_id
            ),
            ChatMessage.local_status == "idle",
            *([ChatMessage.created_at >= cutoff] if cutoff is not None else []),
            ChatMessage.deleted.is_(False),
            ChatMessage.content != "",
        )
        .order_by(ChatMessage.received_at.desc(), ChatMessage.id.desc())
        .limit(1)
    )
    if row is None:
        raise NotFoundError("Ответ этого запуска ещё не сохранён")
    return ChatGenerationResult(content=row.content, draft=chat.draft)


@router.post("/{chat_id}/reset-context", response_model=ChatResponse)
async def reset_chat_context(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> Chat:
    return await chats.reset_context(db, user=user, chat_id=chat_id)


class ChatVisibilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hidden: bool


@router.put("/{chat_id}/visibility", response_model=ChatResponse)
async def update_chat_visibility(
    chat_id: uuid.UUID, body: ChatVisibilityRequest, db: Db, user: CurrentUser
) -> Chat:
    return await chats.set_visibility(db, user=user, chat_id=chat_id, hidden=body.hidden)


class MentionUserResponse(BaseModel):
    user_id: str
    name: str
    avatar_url: str | None = None


class ChatPromptPreviewRequest(BaseModel):
    text: str = Field(max_length=_COMPOSER_TEXT_MAX_LENGTH)


@router.get("/{chat_id}/commands", response_model=list[CommandResponse])
async def get_chat_commands(
    chat_id: uuid.UUID, db: Db, user: CurrentUser, prefix: str = Query(default="", max_length=65)
) -> list[CommandResponse]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return [
        CommandResponse.model_validate(row)
        for row in await chat_commands(db, chat=chat, prefix=prefix)
    ]


@router.get("/{chat_id}/prompt/variables")
async def get_chat_variables(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> list[dict[str, str]]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return await chat_variables(db, chat=chat)


@router.post("/{chat_id}/prompt/preview")
async def preview_chat_prompt(
    chat_id: uuid.UUID, body: ChatPromptPreviewRequest, db: Db, user: CurrentUser
) -> dict[str, str]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return {"rendered_text": (await render_chat_prompt(db, chat=chat, text=body.text)).display}


@router.get("/{chat_id}/mention-users", response_model=list[MentionUserResponse])
async def mention_users(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> list[MentionUserResponse]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    if not chat.slack_team_id:
        return []
    profiles = await db.scalars(
        sa.select(SlackMetadata)
        .where(
            SlackMetadata.user_id == user.id,
            SlackMetadata.team_id == chat.slack_team_id,
            SlackMetadata.kind == "user",
            SlackMetadata.name.is_not(None),
        )
        .order_by(SlackMetadata.name, SlackMetadata.slack_id)
    )
    return [
        MentionUserResponse(
            user_id=profile.slack_id,
            name=profile.name or profile.slack_id,
            avatar_url=profile.avatar_url,
        )
        for profile in profiles
    ]


@router.get("/{chat_id}/messages", response_model=list[MessageResponse])
async def list_messages(chat_id: uuid.UUID, db: Db, user: CurrentUser) -> list[MessageResponse]:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    messages = await chats.list_messages(db, chat=chat)
    return await _message_responses(db=db, user=user, chat=chat, messages=messages)


@router.get("/{chat_id}/messages/page", response_model=MessagePageResponse)
async def message_page(
    *,
    chat_id: uuid.UUID,
    db: Db,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: Annotated[str | None, Query(max_length=100)] = None,
    after: Annotated[str | None, Query(max_length=100)] = None,
    refresh_id: Annotated[list[uuid.UUID] | None, Query(max_length=50)] = None,
) -> MessagePageResponse:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    days, cutoff = await history_window(db, chat)
    expired_unread = await expired_unread_at(db, chat, cutoff)
    messages, more = await chats.message_page(
        db=db, chat=chat, limit=limit, before=before, after=after, cutoff=cutoff
    )
    identities = list(dict.fromkeys(refresh_id or []))
    refreshed = await chats.refresh_messages(db=db, chat=chat, identities=identities, cutoff=cutoff)
    responses = await _message_responses(
        db=db, user=user, chat=chat, messages=[*messages, *refreshed]
    )
    found = {message.id for message in refreshed}
    return MessagePageResponse(
        items=responses[: len(messages)],
        older_cursor=chats.message_cursor(messages[0]) if more and messages and not after else None,
        has_more=more,
        refreshed=responses[len(messages) :],
        removed_ids=[identity for identity in identities if identity not in found],
        history_days=days,
        history_cutoff=cutoff,
        expired_unread_at=expired_unread,
    )


async def _message_responses(
    *, db: AsyncSession, user: User, chat: Chat, messages: list[ChatMessage]
) -> list[MessageResponse]:
    profiles = {}
    if chat.slack_team_id and messages:
        cached = await db.scalars(
            sa.select(SlackMetadata).where(
                SlackMetadata.user_id == user.id,
                SlackMetadata.team_id == chat.slack_team_id,
                SlackMetadata.kind == "user",
                SlackMetadata.slack_id.in_(
                    {message.author for message in messages}
                    | {
                        identity
                        for message in messages
                        for identity in mentioned_user_ids(message.content)
                    }
                ),
            )
        )
        profiles = {profile.slack_id: profile for profile in cached}
    emoji = {}
    reaction_names = {
        str(reaction["name"]) for message in messages for reaction in message.reactions
    }
    reaction_names.update(
        name
        for message in messages
        for name in re.findall(r":([A-Za-z0-9_+\-]+):", message.content)
    )
    if chat.slack_team_id and reaction_names:
        cached_emoji = await db.scalars(
            sa.select(SlackMetadata).where(
                SlackMetadata.user_id == user.id,
                SlackMetadata.team_id == chat.slack_team_id,
                SlackMetadata.kind == "emoji",
                SlackMetadata.slack_id.in_(reaction_names),
            )
        )
        emoji = {entry.slack_id: entry for entry in cached_emoji}
    connection = await db.get(SlackConnection, user.id) if chat.slack_team_id else None
    own_user_id = (
        connection.slack_user_id
        if connection and connection.team_id == chat.slack_team_id
        else None
    )
    result = []
    for message in messages:
        item = MessageResponse.model_validate(message)
        if chat.slack_team_id:
            item.content_parts = [
                MessageTextPart.model_validate(part)
                for part in message_text_parts(item.content, profiles, own_user_id)
            ]
            item.content = display_mentions(item.content, profiles)
        profile = profiles.get(message.author)
        if profile:
            item.author_name = profile.name
            item.author_avatar_url = profile.avatar_url
        for reaction in item.reactions:
            entry = emoji.get(reaction.name)
            if entry:
                reaction.image_url = entry.avatar_url
                reaction.emoji_name = entry.peer_id
        item.emoji = [
            ReactionResponse(
                name=name, count=0, image_url=entry.avatar_url, emoji_name=entry.peer_id
            )
            for name, entry in emoji.items()
            if f":{name}:" in message.content
        ]
        result.append(item)
    return result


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
async def get_chat_file(
    chat_id: uuid.UUID, path: str, db: Db, user: CurrentUser, preview: bool = False
) -> FileResponse:
    await chats.get_chat(db, user=user, chat_id=chat_id)
    if not path.startswith(("slack/", "output/", "sent/")):
        raise NotFoundError("Файл чата не найден")
    target = resolve_inside(chat_artifact_dir(chat_id), path)
    if not target.is_file():
        raise NotFoundError("Файл чата не найден")
    if preview:
        media_type = _IMAGE_PREVIEW_MIME.get(target.suffix.lower())
        if media_type is None or target.stat().st_size > _IMAGE_PREVIEW_MAX_BYTES:
            raise ValidationError("Предпросмотр недоступен для этого файла; скачайте его")
        return FileResponse(
            target,
            filename=target.name,
            media_type=media_type,
            content_disposition_type="inline",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )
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
        subdirs[:] = [
            name for name in subdirs if not name.startswith(".") and not (base / name).is_symlink()
        ]
        for name in names:
            file = base / name
            if name.startswith(".") or file.is_symlink() or not file.is_file():
                continue
            relative = file.relative_to(root).as_posix()
            files.append(
                OutputFileResponse(
                    path=f"output/{relative}",
                    name=file.name if relative.startswith("uploads/") else relative,
                )
            )
    return sorted(files, key=lambda item: item.name)


@router.post("/{chat_id}/files", response_model=OutputFileResponse, status_code=201)
async def upload_chat_file(
    chat_id: uuid.UUID, file: UploadFile, db: Db, user: CurrentUser, attach_to_prompt: bool = False
) -> dict[str, str]:
    return await upload_file(
        db, user_id=user.id, chat_id=chat_id, upload=file, attach_to_prompt=attach_to_prompt
    )


@router.post("/{chat_id}/attachments", response_model=ChatResponse)
async def attach_chat_files(
    chat_id: uuid.UUID, body: AttachFilesRequest, db: Db, user: CurrentUser
) -> Chat:
    return await select_attachments(
        db=db,
        user_id=user.id,
        chat_id=chat_id,
        target=body.target,
        paths=body.paths,
        remove=body.remove,
    )


@router.put("/{chat_id}/draft", response_model=ChatResponse)
async def save_draft(chat_id: uuid.UUID, body: DraftRequest, db: Db, user: CurrentUser) -> Chat:
    chat = await chats.get_chat(db, user=user, chat_id=chat_id)
    return await chats.save_draft(
        db=db,
        chat=chat,
        draft=body.draft,
        prompt=body.prompt,
        expected_draft=body.expected_draft,
        expected_prompt=body.expected_prompt,
    )


@router.post("/{chat_id}/generate", response_model=ChatResponse, status_code=202)
async def generate(chat_id: uuid.UUID, body: GenerateRequest, db: Db, user: CurrentUser) -> Chat:
    chat = await queue_generation(
        db, user=user, chat_id=chat_id, prompt=body.prompt, mode=body.mode
    )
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


class ChatFollowupRequest(BaseModel):
    generation_id: uuid.UUID
    prompt: str = Field(min_length=1, max_length=_COMPOSER_TEXT_MAX_LENGTH)


@router.post("/{chat_id}/followups", response_model=ChatResponse, status_code=202)
async def add_chat_followup(
    chat_id: uuid.UUID, body: ChatFollowupRequest, db: Db, user: CurrentUser
) -> Chat:
    return await queue_followup(
        db, user=user, chat_id=chat_id, generation_id=body.generation_id, prompt=body.prompt
    )


class ChatGenerationStopRequest(BaseModel):
    generation_id: uuid.UUID


@router.post("/{chat_id}/stop", response_model=ChatResponse)
async def stop_chat_generation(
    chat_id: uuid.UUID, body: ChatGenerationStopRequest, db: Db, user: CurrentUser
) -> Chat:
    await chats.get_chat(db, user=user, chat_id=chat_id)
    return await request_stop(db, user=user, chat_id=chat_id, generation_id=body.generation_id)
