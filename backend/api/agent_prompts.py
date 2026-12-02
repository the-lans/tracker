"""
Администратор редактирует второй слой фиксированного каталога.
"""

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import require_admin
from api.schemas.agent_prompts import AgentPromptResponse, AgentPromptUpdate
from db.models.agent_prompts import AgentPromptOverride
from db.models.users import User
from db.session import get_session
from prompts.catalog import definitions
from services.agent_prompts import definition, reset_prompt, update_prompt

router = APIRouter(prefix="/agent-prompts", tags=["admin-agent-prompts"])
Database = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[User, Depends(require_admin)]


def response(key: str, override: AgentPromptOverride | None) -> AgentPromptResponse:
    entry = definition(key)
    return AgentPromptResponse(
        key=key,
        title=entry.title,
        description=entry.description,
        kind=entry.kind,
        text=override.text if override and override.text is not None else entry.text,
        default_text=entry.text,
        variables=entry.variables,
        overridden=override is not None and override.text is not None,
        revision=override.revision if override else 0,
        updated_at=override.updated_at if override else None,
    )


@router.get("", response_model=list[AgentPromptResponse])
async def list_prompts(db: Database, _admin: Admin) -> list[AgentPromptResponse]:
    rows = (
        await db.scalars(
            sa.select(AgentPromptOverride)
            .where(
                AgentPromptOverride.key.in_(definitions()),
            )
            .limit(len(definitions()))
        )
    ).all()
    overrides = {row.key: row for row in rows}
    return [response(key, overrides.get(key)) for key in definitions()]


@router.put("/{key}", response_model=AgentPromptResponse)
async def save_prompt(
    key: str, body: AgentPromptUpdate, db: Database, admin: Admin
) -> AgentPromptResponse:
    await update_prompt(db, key=key, text=body.text, revision=body.revision, admin_id=admin.id)
    override = await db.scalar(
        sa.select(AgentPromptOverride)
        .where(
            AgentPromptOverride.key == key,
        )
        .execution_options(populate_existing=True)
    )
    return response(key, override)


@router.delete("/{key}", response_model=AgentPromptResponse)
async def restore_prompt(
    key: str,
    db: Database,
    admin: Admin,
    revision: Annotated[int, Query(ge=0)],
) -> AgentPromptResponse:
    await reset_prompt(db, key=key, revision=revision, admin_id=admin.id)
    row = await db.scalar(
        sa.select(AgentPromptOverride)
        .where(
            AgentPromptOverride.key == key,
        )
        .execution_options(populate_existing=True)
    )
    return response(key, row)
