"""Подписанный вебхук Slack и личные настройки подключения."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from api.dependencies import get_current_user
from app_logging.config import get_logger
from clients.slack import open_slack_client
from db.models.chats import SlackConnection, SlackEvent, SlackMetadata
from db.models.users import User
from db.session import get_session
from services import slack_event_queue
from services.crypto import encrypt
from services.errors import ConflictError, ValidationError
from services.slack_credentials import connection_secret, connection_token
from services.slack_errors import EXPECTED_SCOPES
from services.slack_metadata import refresh_own_profile
from services.slack_preferences import conversation_choices, update_exclusions

logger = get_logger("slack_webhook")
router = APIRouter(tags=["slack"])
Db = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
_MAX_EVENT_BYTES = 1_000_000
_MAX_CLOCK_DRIFT_SECONDS = 300
_MAX_EXCLUDED_CHANNELS = 500
_SLACK_CHANNEL_ID = re.compile(r"[CDG][A-Z0-9]{1,63}")


def verify_signature(
    *, secret: str, timestamp: str, signature: str, body: bytes, now: float
) -> bool:
    if (
        not secret
        or not timestamp.isascii()
        or not timestamp.isdigit()
        or len(timestamp) > 12
        or not signature.isascii()
        or len(signature) != 67
    ):
        return False
    if abs(now - int(timestamp)) > _MAX_CLOCK_DRIFT_SECONDS:
        return False
    digest = hmac.new(
        secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest("v0=" + digest, signature)


class SlackConnectionResponse(BaseModel):
    excluded_channel_ids: list[str] = Field(default_factory=list)
    unavailable_conversations: list[str] = Field(default_factory=list)
    connected: bool
    team_id: str | None = None
    slack_user_id: str | None = None
    sync_error: str | None = None
    personal_credentials: bool = False
    sync_warning: str | None = None
    scopes_checked: bool = False
    missing_scopes: list[str] = Field(default_factory=list)
    failed_events: int = 0
    display_name: str | None = None
    avatar_url: str | None = None


@router.get("/profile/slack", response_model=SlackConnectionResponse)
async def get_connection(db: Db, user: CurrentUser) -> SlackConnectionResponse:
    connection = await db.get(SlackConnection, user.id)
    profile = (
        await db.get(SlackMetadata, (user.id, connection.team_id, "user", connection.slack_user_id))
        if connection
        else None
    )
    return SlackConnectionResponse(
        excluded_channel_ids=connection.excluded_channel_ids or [] if connection else [],
        unavailable_conversations=[
            f"{item['channel_id']}: {item['code']} · повторная проверка {item['retry_at']}"
            for item in (connection.unavailable_reads or {}).values()
        ]
        if connection
        else [],
        display_name=profile.name if profile else None,
        avatar_url=profile.avatar_url if profile else None,
        connected=connection is not None,
        team_id=connection.team_id if connection else None,
        slack_user_id=connection.slack_user_id if connection else None,
        sync_error=connection.sync_error if connection else None,
        personal_credentials=bool(connection and connection.token_encrypted),
        sync_warning=connection.sync_warning if connection else None,
        scopes_checked=connection is not None and connection.granted_scopes is not None,
        missing_scopes=sorted(EXPECTED_SCOPES - set(connection.granted_scopes))
        if connection and connection.granted_scopes is not None
        else [],
        failed_events=await slack_event_queue.failed_event_count(db, user_id=user.id),
    )


class SlackConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    signing_secret: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    slack_user_id: str = Field(pattern=r"^[UW][A-Z0-9]{1,63}$")


@router.put("/profile/slack", response_model=SlackConnectionResponse)
async def save_connection(
    body: SlackConnectionRequest, db: Db, user: CurrentUser
) -> SlackConnectionResponse:
    connection = await db.get(SlackConnection, user.id)
    token = (
        body.token.get_secret_value()
        if body.token
        else (connection_token(connection) if connection and connection.token_encrypted else "")
    )
    secret = (
        body.signing_secret.get_secret_value()
        if body.signing_secret
        else (
            connection_secret(connection)
            if connection and connection.signing_secret_encrypted
            else ""
        )
    )
    if not token or not secret:
        raise ValidationError("Введите пользовательский токен и Signing Secret Slack")
    async with open_slack_client(token) as client:
        identity = await client.identity()
    if identity.user_id != body.slack_user_id:
        raise ValidationError("Slack User ID не совпадает с владельцем токена")
    if connection and (
        connection.team_id != identity.team_id or connection.slack_user_id != identity.user_id
    ):
        raise ConflictError("Сначала отключите прежний аккаунт Slack")
    if connection is None:
        connection = SlackConnection(
            user_id=user.id, team_id=identity.team_id, slack_user_id=identity.user_id
        )
        db.add(connection)
    connection.token_encrypted = encrypt(token)
    connection.signing_secret_encrypted = encrypt(secret)
    connection.sync_error = None
    connection.granted_scopes = list(identity.scopes) if identity.scopes is not None else None
    async with open_slack_client(token) as client:
        await refresh_own_profile(db, client, connection=connection)
    await db.commit()
    from tasks.slack import sync_slack_connection

    try:
        sync_slack_connection.delay(str(user.id))
    except Exception:
        logger.exception("slack_sync_enqueue_failed", user_id=str(user.id))
    return await get_connection(db, user)


class SlackExclusionsRequest(BaseModel):
    channel_ids: list[str] = Field(max_length=_MAX_EXCLUDED_CHANNELS)


@router.put("/profile/slack/exclusions", response_model=SlackConnectionResponse)
async def save_exclusions(
    body: SlackExclusionsRequest, db: Db, user: CurrentUser
) -> SlackConnectionResponse:
    connection = await db.scalar(
        sa.select(SlackConnection).where(SlackConnection.user_id == user.id).with_for_update()
    )
    if connection is None:
        raise ValidationError("Сначала подключите Slack")
    if any(_SLACK_CHANNEL_ID.fullmatch(channel) is None for channel in body.channel_ids):
        raise ValidationError("Некорректный ID чата Slack")
    await update_exclusions(db, connection=connection, channel_ids=body.channel_ids)
    return await get_connection(db, user)


@router.get("/profile/slack/conversations")
async def exclusion_choices(db: Db, user: CurrentUser) -> list[dict[str, str]]:
    connection = await db.get(SlackConnection, user.id)
    if connection is None:
        return []
    async with open_slack_client(connection_token(connection)) as client:
        choices = await conversation_choices(db, client, connection=connection)
    await db.commit()
    return choices


@router.post("/profile/slack/retry", response_model=SlackConnectionResponse)
async def retry_failed_events(db: Db, user: CurrentUser) -> SlackConnectionResponse:
    await slack_event_queue.retry_failed_events(db, user_id=user.id)
    # Долговечная очередь будет подхвачена существующим периодическим восстановлением.
    return await get_connection(db, user)


@router.delete("/profile/slack", response_model=SlackConnectionResponse)
async def delete_connection(db: Db, user: CurrentUser) -> SlackConnectionResponse:
    # Уже сохранённая история остаётся личной; необработанные события удаляются.
    await db.execute(sa.delete(SlackEvent).where(SlackEvent.user_id == user.id))
    await db.execute(sa.delete(SlackMetadata).where(SlackMetadata.user_id == user.id))
    await db.execute(sa.delete(SlackConnection).where(SlackConnection.user_id == user.id))
    await db.commit()
    return SlackConnectionResponse(connected=False)


@router.post("/slack/events", include_in_schema=False)
async def slack_events(request: Request, db: Db) -> Response:
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > _MAX_EVENT_BYTES:
            return Response(status_code=413)
    body = bytes(chunks)
    try:
        payload: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return Response(status_code=400)
    if not isinstance(payload, dict):
        return Response(status_code=400)
    challenge_request = payload.get("type") == "url_verification"
    query = sa.select(SlackConnection)
    if not challenge_request:
        team = payload.get("team_id")
        if not isinstance(team, str):
            return Response(status_code=400)
        query = query.where(SlackConnection.team_id == team)
    connections = list((await db.scalars(query)).all())

    def valid(secret: str) -> bool:
        return verify_signature(
            secret=secret,
            timestamp=request.headers.get("x-slack-request-timestamp", ""),
            signature=request.headers.get("x-slack-signature", ""),
            body=body,
            now=time.time(),
        )

    connections = [c for c in connections if valid(connection_secret(c))]
    legacy_valid = valid(os.environ.get("SLACK_SIGNING_SECRET", ""))
    if not connections and not legacy_valid:
        return Response(status_code=401)
    if challenge_request:
        challenge = payload.get("challenge")
        return (
            JSONResponse({"challenge": challenge})
            if isinstance(challenge, str)
            else Response(status_code=400)
        )
    event_id, team_id, event = payload.get("event_id"), payload.get("team_id"), payload.get("event")
    if (
        payload.get("type") != "event_callback"
        or not isinstance(event_id, str)
        or not 1 <= len(event_id) <= 128
        or not isinstance(team_id, str)
        or not 1 <= len(team_id) <= 64
        or not isinstance(event, dict)
    ):
        return Response(status_code=400)
    from tasks.slack import process_slack_event

    pending: list[str] = []
    for connection in connections:
        key = f"{connection.user_id.hex}:{event_id}" if connection.token_encrypted else event_id
        inserted = await db.scalar(
            insert(SlackEvent)
            .values(
                event_id=key,
                team_id=team_id,
                user_id=connection.user_id,
                payload=payload,
                status="queued",
            )
            .on_conflict_do_nothing(index_elements=[SlackEvent.event_id])
            .returning(SlackEvent.event_id)
        )
        if inserted:
            pending.append(inserted)
    await db.commit()
    for key in pending:
        try:
            process_slack_event.delay(key)
        except Exception:
            logger.exception("slack_event_enqueue_failed", event_id=key)
    return Response(status_code=200)
