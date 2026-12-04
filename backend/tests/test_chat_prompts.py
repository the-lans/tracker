"""Команды чата: аргументы, личный доступ, переменные и снимок секретов."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import ChatMessage
from db.models.enums import EnvVariableScope, NodeType
from db.models.env_vars import EnvVariable
from db.models.pipelines import Node
from db.models.users import User
from services.chat_generation import queue_generation
from services.chat_prompts import render_chat_prompt
from services.chats import create_chat
from services.crypto import decrypt, encrypt
from services.template_context import SECRET_MASK


async def command(db: AsyncSession, user: User, **values: object) -> Node:
    node = Node(
        created_by=user.id,
        name="Ревью",
        description="Проверить",
        is_library_item=True,
        slash_name="review",
        node_type=NodeType.PLAIN_PROMPT,
        prompt_template="Проверь $1. $ARGUMENTS",
        **values,
    )
    db.add(node)
    await db.flush()
    return node


async def test_chat_command_arguments_and_snapshot(
    db_session: AsyncSession, current_user: User
) -> None:
    node = await command(db_session, current_user)
    node.prompt_template = "{{chat.title}} / $1 / $ARGUMENTS / {{env.TOKEN}}"
    env = EnvVariable(
        key="TOKEN",
        scope=EnvVariableScope.GLOBAL,
        is_secret=True,
        value_encrypted=encrypt("private-token"),
    )
    db_session.add(env)
    chat = await create_chat(db_session, user=current_user, title="Мой чат")
    queued = await queue_generation(
        db_session,
        user=current_user,
        chat_id=chat.id,
        prompt='/review "любой текст"',
        mode="discussion",
    )
    actual = decrypt(queued.generation_input_encrypted or "")
    assert queued.generation_prompt is not None
    assert "Мой чат / любой текст" in actual
    assert "private-token" in actual and "private-token" not in queued.generation_prompt
    assert SECRET_MASK in queued.generation_prompt
    row = await db_session.get(ChatMessage, queued.generation_id)
    assert row and row.local_prompt == '/review "любой текст"'
    node.prompt_template = "Другая версия"
    env.value_encrypted = encrypt("changed-token")
    await db_session.commit()
    await db_session.refresh(queued)
    assert decrypt(queued.generation_input_encrypted or "") == actual


async def test_commands_are_personal_and_keep_task_templates_in_list(
    db_session: AsyncSession,
    current_user: User,
    admin_user: User,
    authed_client: AsyncClient,
) -> None:
    node = await command(db_session, current_user)
    node.prompt_template = "{{task.title}}: $ARGUMENTS"
    other = await command(db_session, admin_user)
    other.slash_name = "private"
    chat = await create_chat(db_session, user=current_user, title="Чат")
    listed = (await authed_client.get(f"/chats/{chat.id}/commands")).json()
    assert [item["slash_name"] for item in listed] == ["review"]
    preview = await authed_client.post(
        f"/chats/{chat.id}/prompt/preview", json={"text": "/review текст"}
    )
    assert preview.status_code == 422 and "task.title" in preview.text
    assert (
        await authed_client.post(f"/chats/{chat.id}/generate", json={"prompt": "/private"})
    ).status_code == 404
    assert (
        await authed_client.post(f"/chats/{chat.id}/generate", json={"prompt": "/missing"})
    ).status_code == 404


async def test_preview_variables_masks_secrets_and_rejects_task_fields(
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
) -> None:
    chat = await create_chat(db_session, user=current_user, title="Название")
    chat.session_id = "session-123"
    db_session.add(
        EnvVariable(
            key="SECRET",
            scope=EnvVariableScope.GLOBAL,
            is_secret=True,
            value_encrypted=encrypt("hidden-value"),
        )
    )
    await db_session.commit()
    preview = await authed_client.post(
        f"/chats/{chat.id}/prompt/preview",
        json={"text": "{{chat.title}} {{session.id}} {{env.SECRET}}"},
    )
    assert preview.status_code == 200
    assert preview.json()["rendered_text"] == f"Название session-123 {SECRET_MASK}"
    for value in ("{{task.code}}", "{{node.llm_output}}", "{{chat.unknown}}"):
        failed = await authed_client.post(f"/chats/{chat.id}/generate", json={"prompt": value})
        assert failed.status_code == 422


async def test_script_is_not_available_in_chat(
    db_session: AsyncSession, current_user: User
) -> None:
    from services.chat_prompts import chat_commands
    from services.errors import ValidationError

    node = await command(db_session, current_user)
    node.node_type = NodeType.SCRIPT
    node.prompt_template = None
    chat = await create_chat(db_session, user=current_user, title="Чат")
    assert await chat_commands(db_session, chat=chat, prefix="") == []
    with pytest.raises(ValidationError, match="без запуска скриптов"):
        await render_chat_prompt(db_session, chat=chat, text="/review аргументы")


async def test_every_listed_variable_renders_with_and_without_slack_fields(
    db_session: AsyncSession,
    current_user: User,
    authed_client: AsyncClient,
) -> None:
    from services.templating import CHAT_FIELDS

    chat = await create_chat(db_session, user=current_user, title="Название с пробелами")
    chat.draft = "Черновик"
    chat.session_id = "session-1"
    chat.slack_team_id = "T1"
    chat.slack_channel_id = "C1"
    chat.slack_thread_ts = "123.000001"
    db_session.add(
        EnvVariable(
            key="DOMAIN",
            scope=EnvVariableScope.GLOBAL,
            is_secret=False,
            value_encrypted=encrypt("example.test"),
        )
    )
    await db_session.commit()
    listed = (await authed_client.get(f"/chats/{chat.id}/prompt/variables")).json()
    names = {row["name"] for row in listed}
    assert names == {"chat." + field for field in CHAT_FIELDS} | {"session.id", "env.DOMAIN"}
    assert "env.NAME" not in names
    for name in names:
        rendered = await render_chat_prompt(db_session, chat=chat, text="{{" + name + "}}")
        assert rendered.text and "{{" not in rendered.text
    chat.session_id = None
    chat.slack_team_id = None
    chat.slack_channel_id = None
    chat.slack_thread_ts = None
    for name in (
        "session.id",
        "chat.slack_team_id",
        "chat.slack_channel_id",
        "chat.slack_thread_ts",
    ):
        assert (await render_chat_prompt(db_session, chat=chat, text="{{" + name + "}}")).text == ""


async def test_variables_in_command_arguments_preserve_boundaries_and_mask_secrets(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    node = await command(db_session, current_user)
    node.prompt_template = "$1 | $2 | $ARGUMENTS"
    chat = await create_chat(db_session, user=current_user, title='Название "с пробелами"')
    db_session.add(
        EnvVariable(
            key="TOKEN",
            scope=EnvVariableScope.GLOBAL,
            is_secret=True,
            value_encrypted=encrypt('secret "two words"'),
        )
    )
    await db_session.commit()
    result = await render_chat_prompt(
        db_session, chat=chat, text="/review {{ chat.title }} {{env.TOKEN}}"
    )
    assert result.text.startswith('Название "с пробелами" | secret "two words" |')
    assert 'secret "two words"' not in result.display and SECRET_MASK in result.display
    # Substituted values are data, not another round of template expansion.
    chat.title = "{{env.TOKEN}}"
    result = await render_chat_prompt(db_session, chat=chat, text="/review {{chat.title}} plain")
    assert "{{env.TOKEN}}" in result.text and "secret" not in result.text


async def test_unknown_env_and_task_variable_in_arguments_fail_early(
    db_session: AsyncSession,
    current_user: User,
) -> None:
    from services.errors import ValidationError

    await command(db_session, current_user)
    chat = await create_chat(db_session, user=current_user, title="Чат")
    for text in ("{{env.NOT_DEFINED}}", "/review {{env.NOT_DEFINED}}", "/review {{task.title}}"):
        with pytest.raises(ValidationError):
            await queue_generation(db_session, user=current_user, chat_id=chat.id, prompt=text)
        assert chat.generation_id is None
