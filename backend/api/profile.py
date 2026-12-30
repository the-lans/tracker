"""
Профиль пользователя (раздел 15.1 ТЗ): данные, SSH-ключ, SFTP, Jira, пороги LLM.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_current_user
from api.schemas import (
    JiraConnectionUpdateRequest,
    LlmCompactUpdateRequest,
    LlmThresholdsUpdateRequest,
    SftpConnectionResponse,
    SshKeyUpdateRequest,
    UserResponse,
)
from api.schemas.admin import CiAgentModelUpdateRequest
from db.models.enums import ReasoningEffort
from db.models.users import MAX_RETENTION_DAYS, User
from db.session import get_session
from services.ci_settings import CiProviderOption, ci_options, validate_ci_settings
from services.jira_import import clear_jira_connection, update_jira_connection
from services.sftp_connection import SftpConnection, sftp_connection_for
from services.users import (
    clear_ssh_public_key,
    set_chat_auto_hide_days,
    set_chat_start_llm_account,
    set_ci_agent_model,
    set_git_identity,
    set_llm_compact_on_switch,
    set_llm_switch_threshold,
    set_ssh_public_key,
)

router = APIRouter(prefix="/profile", tags=["profile"])


@router.get("", response_model=UserResponse)
async def get_profile(current_user: Annotated[User, Depends(get_current_user)]) -> User:
    return current_user


@router.get("/sftp", response_model=SftpConnectionResponse)
async def get_sftp_connection(
    current_user: Annotated[User, Depends(get_current_user)],
) -> SftpConnection:
    """
    Раздел 15.1: хост, порт, логин и отпечаток ключа сервера для инструкции подключения.
    """
    return sftp_connection_for(current_user)


@router.put("/ssh-key", response_model=UserResponse)
async def update_ssh_key(
    body: SshKeyUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """
    Один ключ на пользователя: новый ключ заменяет прежний (решение №16 плана).
    """
    return await set_ssh_public_key(db_session, user=current_user, public_key=body.public_key)


@router.delete("/ssh-key", response_model=UserResponse)
async def delete_ssh_key(
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    return await clear_ssh_public_key(db_session, user=current_user)


@router.put("/jira", response_model=UserResponse)
async def update_jira(
    body: JiraConnectionUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Раздел 15.6: личный доступ к Jira; токен в ответе не возвращается."""
    return await update_jira_connection(
        db_session,
        user=current_user,
        email=body.jira_email,
        token=body.jira_token,
    )


@router.delete("/jira", response_model=UserResponse)
async def delete_jira(
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    return await clear_jira_connection(db_session, user=current_user)


@router.put("/llm-thresholds", response_model=UserResponse)
async def update_llm_thresholds(
    body: LlmThresholdsUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Раздел 15.1, 19.7: порог 5-часового окна LLM-аккаунтов, 1..100%."""
    return await set_llm_switch_threshold(
        db_session,
        user=current_user,
        five_hour_pct=body.five_hour_pct,
    )


@router.put("/llm-compact", response_model=UserResponse)
async def update_llm_compact(
    body: LlmCompactUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """Раздел 15.1, 19.7: «Сжимать контекст при смене LLM-аккаунта»."""
    return await set_llm_compact_on_switch(
        db_session,
        user=current_user,
        enabled=body.enabled,
    )


@router.put("/ci-agent-model", response_model=UserResponse)
async def update_ci_agent_model(
    body: CiAgentModelUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    await validate_ci_settings(
        db=db_session,
        user=current_user,
        provider=body.provider if body.provider is not None else current_user.ci_agent_provider,
        model=body.model,
        effort=body.effort or ReasoningEffort(current_user.ci_agent_effort),
    )
    return await set_ci_agent_model(
        db_session,
        user=current_user,
        model=body.model,
        provider=body.provider,
        effort=body.effort,
    )


class ChatStartAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: uuid.UUID | None


@router.put("/chat-start-account", response_model=UserResponse)
async def update_chat_start_account(
    body: ChatStartAccountRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    return await set_chat_start_llm_account(
        db_session, user=current_user, account_id=body.account_id
    )


@router.get("/ci-agent-options")
async def get_ci_agent_options(
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> list[CiProviderOption]:
    return await ci_options(db_session, user=current_user)


class ChatAutoHideUpdateRequest(BaseModel):
    days: int = Field(ge=0, le=MAX_RETENTION_DAYS, strict=True)


@router.put("/chat-auto-hide", response_model=UserResponse)
async def update_chat_auto_hide(
    body: ChatAutoHideUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    return await set_chat_auto_hide_days(db_session, user=current_user, days=body.days)


class GitIdentityUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    git_user_name: str | None = Field(max_length=200)
    git_user_email: str | None = Field(max_length=254)

    @field_validator("git_user_name", "git_user_email")
    @classmethod
    def validate_identity_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(ord(char) < 32 or ord(char) == 127 or char in "<>" for char in value):
            raise ValueError("Имя и email Git не должны содержать управляющие символы или < >")
        return value or None

    @model_validator(mode="after")
    def validate_pair(self) -> GitIdentityUpdateRequest:
        if bool(self.git_user_name) != bool(self.git_user_email):
            raise ValueError("Укажите имя и email Git вместе или очистите оба поля")
        if self.git_user_email:
            email = self.git_user_email
            if email.count("@") != 1 or any(char.isspace() for char in email):
                raise ValueError("Некорректный email Git")
            local, domain = email.split("@")
            if (
                not local
                or not domain
                or "." not in domain
                or domain.startswith(".")
                or domain.endswith(".")
            ):
                raise ValueError("Некорректный email Git")
        return self


@router.put("/git-identity", response_model=UserResponse)
async def update_git_identity(
    body: GitIdentityUpdateRequest,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    return await set_git_identity(
        db_session, user=current_user, name=body.git_user_name, email=body.git_user_email
    )
