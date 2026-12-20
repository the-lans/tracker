"""Команды-промпты и переменные в личном контексте чата."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat
from db.models.enums import EnvVariableScope, NodeType
from db.models.env_vars import EnvVariable
from db.models.pipelines import Node
from services.chat_files import output_file
from services.chat_paths import chat_workdir
from services.chat_titles import short_chat_title
from services.command_arguments import parse_invocation, prepare_arguments
from services.crypto import decrypt
from services.errors import NotFoundError, ValidationError
from services.library_commands import list_commands
from services.slack_events import chat_artifact_dir
from services.template_context import SECRET_MASK, RenderedText
from services.templating import CHAT_FIELDS, VARIABLE_PATTERN, render_arguments, render_template


async def chat_commands(db: AsyncSession, *, chat: Chat, prefix: str) -> list[Node]:
    return list(
        await list_commands(
            db,
            owner_id=chat.user_id,
            prefix=prefix,
            limit=50,
            offset=0,
            node_type=NodeType.PLAIN_PROMPT,
        )
    )


def chat_context(chat: Chat) -> dict[str, str]:
    context = {
        f"chat.{key}": str(getattr(chat, key) or "")
        for key in CHAT_FIELDS
        if key not in {"repos_path", "artifacts_path"}
    }
    context.update(
        {
            "chat.title": short_chat_title(chat.title),
            "chat.repos_path": str(chat_workdir(chat.id, create=False) / "repositories"),
            "chat.artifacts_path": str(chat_artifact_dir(chat.id)),
            "session.id": chat.session_id or "",
        }
    )
    return context


async def chat_variables(db: AsyncSession, *, chat: Chat) -> list[dict[str, str]]:
    context = chat_context(chat)
    variables = [
        {
            "name": name,
            "description": "Значение отсутствует" if not value else "Поле чата или сессии",
        }
        for name, value in sorted(context.items())
    ]
    keys = await db.scalars(
        sa.select(EnvVariable.key)
        .where(
            EnvVariable.scope == EnvVariableScope.GLOBAL,
        )
        .order_by(EnvVariable.key)
    )
    for key in sorted(set(keys)):
        if VARIABLE_PATTERN.fullmatch("{{env." + key + "}}"):
            variables.append({"name": "env." + key, "description": "Глобальная переменная"})
    return variables


async def render_chat_prompt(db: AsyncSession, *, chat: Chat, text: str) -> RenderedText:
    template = text
    arguments = None
    node = None
    if text.lstrip().startswith("/"):
        arguments = parse_invocation(text)
        node = await db.scalar(
            sa.select(Node).where(
                Node.created_by == chat.user_id,
                Node.is_library_item.is_(True),
                Node.is_archived.is_(False),
                Node.slash_name == arguments.name,
            )
        )
        if node is None:
            raise NotFoundError("Команда не найдена в вашей библиотеке")
        if node.node_type is not NodeType.PLAIN_PROMPT:
            raise ValidationError("В чатах доступны только команды-промпты, без запуска скриптов")
        template = node.prompt_template or ""
    context = chat_context(chat)
    if node is not None:
        context["node.guide_url"] = node.guide_url or ""
    display = dict(context)
    source = template + ("\n" + arguments.raw if arguments is not None else "")
    for namespace, key in VARIABLE_PATTERN.findall(source):
        variable = f"{namespace}.{key}"
        if namespace != "env":
            if variable not in context:
                raise ValidationError(f"Переменная {{{{{variable}}}}} недоступна в чате")
            continue
        row = await db.scalar(
            sa.select(EnvVariable).where(
                EnvVariable.scope == EnvVariableScope.GLOBAL,
                EnvVariable.key == key,
            )
        )
        if row is None:
            raise ValidationError(f"Глобальная переменная {{{{env.{key}}}}} не найдена")
        value = decrypt(row.value_encrypted)
        context[variable] = value
        display[variable] = SECRET_MASK if row and row.is_secret and value else value
    if arguments is None:
        return with_attachments(
            chat,
            RenderedText(
                text=render_template(template, context), display=render_template(template, display)
            ),
        )

    def expand(values: dict[str, str]) -> str:
        rendered_arguments = render_arguments(arguments.raw, name=arguments.name, context=values)
        prepared = prepare_arguments(template, rendered_arguments)
        return prepared.expand(render_template(prepared.text, values))

    return with_attachments(chat, RenderedText(text=expand(context), display=expand(display)))


def with_attachments(chat: Chat, rendered: RenderedText) -> RenderedText:
    if not chat.prompt_attachments:
        return rendered
    suffix = "\n\nВнутренние вложения промпта (прочитай перед ответом):\n" + "\n".join(
        str(output_file(chat.id, path)) for path in chat.prompt_attachments
    )
    return RenderedText(text=rendered.text + suffix, display=rendered.display + suffix)
