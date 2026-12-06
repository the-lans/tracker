"""MCP из шаблонов: единая выборка для задач и чатов."""

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.mcp import McpServer
from db.models.repositories import Repository, TemplateMcpServer


async def repository_mcp_servers(
    db: AsyncSession, repository_ids: list[uuid.UUID]
) -> list[McpServer]:
    if not repository_ids:
        return []
    return list(
        await db.scalars(
            sa.select(McpServer)
            .join(TemplateMcpServer, TemplateMcpServer.mcp_server_id == McpServer.id)
            .join(Repository, Repository.default_template_id == TemplateMcpServer.template_id)
            .where(Repository.id.in_(repository_ids))
            .distinct()
        )
    )
