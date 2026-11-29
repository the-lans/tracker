"""Подписанный вебхук Slack и подключение пользователя к токену сервера."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from api.dependencies import get_current_user, require_admin
from app_logging.config import get_logger
from clients.slack import open_slack_client
from db.models.chats import SlackConnection, SlackEvent
from db.models.users import User
from db.session import get_session
from services.errors import ConflictError, ServiceUnavailableError, ValidationError

logger = get_logger("slack_webhook")
router = APIRouter(tags=["slack"])
Db = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
CurrentAdmin = Annotated[User, Depends(require_admin)]
_MAX_EVENT_BYTES = 1_000_000
_MAX_CLOCK_DRIFT_SECONDS = 300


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
    connected: bool
    team_id: str | None = None
    slack_user_id: str | None = None
    sync_error: str | None = None


@router.get("/profile/slack", response_model=SlackConnectionResponse)
async def get_connection(db: Db, user: CurrentUser) -> SlackConnectionResponse:
    connection = await db.get(SlackConnection, user.id)
    return SlackConnectionResponse(
        connected=connection is not None,
        team_id=connection.team_id if connection else None,
        slack_user_id=connection.slack_user_id if connection else None,
        sync_error=connection.sync_error if connection else None,
    )


@router.post("/profile/slack/connect", response_model=SlackConnectionResponse)
async def connect(db: Db, user: CurrentAdmin) -> SlackConnectionResponse:
    token = os.environ.get("SLACK_USER_TOKEN", "")
    expected_user = os.environ.get("MY_SLACK_USER_ID", "")
    if not token or not expected_user or not os.environ.get("SLACK_SIGNING_SECRET"):
        raise ServiceUnavailableError("Подключение Slack не настроено на сервере")
    async with open_slack_client(token) as client:
        identity = await client.identity()
    if identity.user_id != expected_user:
        raise ValidationError("Пользователь токена Slack не совпадает с настройкой сервера")
    # Серверный токен единственный; его нельзя привязать к другому пользователю.
    existing = await db.scalar(
        sa.select(SlackConnection).where(SlackConnection.team_id == identity.team_id)
    )
    if existing is not None and existing.user_id != user.id:
        raise ConflictError("Подключение Slack уже принадлежит другому пользователю")
    connection = await db.get(SlackConnection, user.id)
    if connection is not None and connection.team_id != identity.team_id:
        raise ConflictError("У пользователя уже подключено другое рабочее пространство Slack")
    if connection is None:
        db.add(
            SlackConnection(
                user_id=user.id, team_id=identity.team_id, slack_user_id=identity.user_id
            )
        )
    else:
        connection.slack_user_id = identity.user_id
    await db.commit()
    from tasks.slack import sync_slack_connection

    try:
        sync_slack_connection.delay(str(user.id))
    except Exception:
        logger.exception("slack_sync_enqueue_failed", user_id=str(user.id))
    return SlackConnectionResponse(
        connected=True, team_id=identity.team_id, slack_user_id=identity.user_id
    )


@router.post("/slack/events", include_in_schema=False)
async def slack_events(request: Request, db: Db) -> Response:
    secret = os.environ.get("SLACK_SIGNING_SECRET", "")
    if not secret:
        raise ServiceUnavailableError("Приём событий Slack не настроен")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > _MAX_EVENT_BYTES:
            return Response(status_code=413)
    body = bytes(chunks)
    if not verify_signature(
        secret=secret,
        timestamp=request.headers.get("x-slack-request-timestamp", ""),
        signature=request.headers.get("x-slack-signature", ""),
        body=body,
        now=time.time(),
    ):
        return Response(status_code=401)
    try:
        payload: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return Response(status_code=400)
    if not isinstance(payload, dict):
        return Response(status_code=400)
    if payload.get("type") == "url_verification":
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
    connection = await db.scalar(
        sa.select(SlackConnection.user_id).where(SlackConnection.team_id == team_id)
    )
    if connection is None:
        # Не сохраняем содержимое чужого workspace.
        return Response(status_code=200)
    inserted = await db.scalar(
        insert(SlackEvent)
        .values(event_id=event_id, team_id=team_id, payload=payload, status="queued")
        .on_conflict_do_nothing(index_elements=[SlackEvent.event_id])
        .returning(SlackEvent.event_id)
    )
    await db.commit()
    if inserted:
        from tasks.slack import process_slack_event

        try:
            process_slack_event.delay(event_id)
        except Exception:
            # Восстановление очереди подберёт уже сохранённое событие.
            logger.exception("slack_event_enqueue_failed", event_id=event_id)
    return Response(status_code=200)
