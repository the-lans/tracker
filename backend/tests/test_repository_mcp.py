"""MCP доступны только через шаблоны выбранных репозиториев, без дублей."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from db.models.enums import McpAuthType
from db.models.mcp import McpServer
from db.models.repositories import Template, TemplateMcpServer
from db.models.users import User
from services.crypto import encrypt
from services.repository_mcp import repository_mcp_servers
from tests.factories import make_repository


class TestRepositoryMcp:
    async def test_selected_repository_templates(
        self, db_session: AsyncSession, current_user: User
    ) -> None:
        template = Template(
            id=uuid.uuid4(), name="Общий шаблон", files={}, created_by=current_user.id
        )
        selected = McpServer(
            id=uuid.uuid4(),
            name="Selected",
            url="https://mcp.example/selected",
            auth_type=McpAuthType.NONE,
            auth_config_encrypted=encrypt(""),
            has_stateful_resource=False,
        )
        other = McpServer(
            id=uuid.uuid4(),
            name="Other",
            url="https://mcp.example/other",
            auth_type=McpAuthType.NONE,
            auth_config_encrypted=encrypt(""),
            has_stateful_resource=False,
        )
        db_session.add_all([template, selected, other])
        await db_session.flush()
        first = await make_repository(db_session, name="first")
        second = await make_repository(db_session, name="second")
        first.default_template_id = second.default_template_id = template.id
        db_session.add(TemplateMcpServer(template_id=template.id, mcp_server_id=selected.id))
        await db_session.flush()
        assert [
            item.id for item in await repository_mcp_servers(db_session, [first.id, second.id])
        ] == [selected.id]
        assert await repository_mcp_servers(db_session, []) == []
