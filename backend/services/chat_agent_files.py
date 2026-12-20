"""
У агента есть только подготовка вложений текущего черновика, без отправки.
"""

import json
import uuid
from typing import Any

from claude_agent_sdk.types import McpSdkServerConfig

from clients.host_tools import create_sdk_mcp_server, tool
from db.session import async_session_factory
from services.chat_files import MAX_ATTACHMENTS, select_attachments
from services.errors import AppError


def build_chat_file_tools(
    *, user_id: uuid.UUID, chat_id: uuid.UUID, generation_id: uuid.UUID
) -> McpSdkServerConfig:
    @tool(
        "attach",
        "Attach internal output files to the draft for user review. Never sends to Slack. "
        "Paths are relative to the chat scope and start with output/.",
        {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": MAX_ATTACHMENTS,
                }
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
    )
    async def attach(args: dict[str, Any]) -> dict[str, Any]:
        try:
            paths = args.get("paths")
            if (
                not isinstance(paths, list)
                or not paths
                or len(paths) > MAX_ATTACHMENTS
                or not all(isinstance(p, str) for p in paths)
            ):
                raise ValueError("Укажите до 10 путей файлов output/…")
            async with async_session_factory() as db:
                chat = await select_attachments(
                    db=db,
                    user_id=user_id,
                    chat_id=chat_id,
                    target="draft",
                    paths=paths,
                    generation_id=generation_id,
                )
                result = {"draft_attachments": chat.draft_attachments, "sent": False}
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
        except (AppError, ValueError) as exc:
            return {"is_error": True, "content": [{"type": "text", "text": str(exc)}]}

    return create_sdk_mcp_server(name="tracker-chat", tools=[attach])
