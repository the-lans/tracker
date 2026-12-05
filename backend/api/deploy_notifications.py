"""
Административные настройки и предпросмотр уведомлений деплоя.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import require_admin
from api.schemas import DeployTelegramResponse, DeployTelegramUpdate, PreviewBody
from db.models.settings import SystemSettings
from db.models.users import User
from db.session import get_session
from services.deploy_settings import DeploySettingsUpdate, update_deploy_settings
from services.deploy_telegram import send_test_message
from services.deploy_templates import (
    DEFAULT_TEMPLATES,
    VARIABLES,
    render_template,
)
from services.errors import ValidationError
from services.system_settings import get_system_settings

router = APIRouter(prefix="/system-settings/deploy-telegram", tags=["admin-settings"])
Admin = Annotated[User, Depends(require_admin)]
Session = Annotated[AsyncSession, Depends(get_session)]


def response(settings: SystemSettings) -> DeployTelegramResponse:
    return DeployTelegramResponse(
        enabled=settings.deploy_telegram_enabled,
        waiting_enabled=settings.deploy_telegram_waiting_enabled,
        channel=settings.deploy_telegram_channel,
        token_set=bool(settings.deploy_telegram_token_encrypted),
        templates=settings.deploy_telegram_templates or dict(DEFAULT_TEMPLATES),
    )


@router.get("", response_model=DeployTelegramResponse)
async def read_settings(db_session: Session, _admin: Admin) -> DeployTelegramResponse:
    return response(await get_system_settings(db_session))


@router.put("", response_model=DeployTelegramResponse)
async def save_settings(
    body: DeployTelegramUpdate,
    db_session: Session,
    _admin: Admin,
) -> DeployTelegramResponse:
    settings = await update_deploy_settings(
        db_session,
        update=DeploySettingsUpdate(
            enabled=body.enabled,
            waiting_enabled=body.waiting_enabled,
            channel=body.channel,
            templates=body.templates,
            clear_token=body.clear_token,
            token=body.token.get_secret_value() if body.token else None,
        ),
    )
    return response(settings)


@router.get("/variables")
async def variables(_admin: Admin) -> dict[str, tuple[str, str, str]]:
    return VARIABLES


@router.post("/preview")
async def preview(body: PreviewBody, _admin: Admin) -> dict[str, str]:
    try:
        rendered = render_template(
            body.template, {key: value[1] for key, value in VARIABLES.items()}
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return {"html": rendered}


@router.post("/test")
async def test_message(body: PreviewBody, db_session: Session, _admin: Admin) -> dict[str, bool]:
    await send_test_message(db_session, template=body.template)
    return {"sent": True}
