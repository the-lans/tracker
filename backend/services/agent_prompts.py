"""
Переопределения каталога и неизменяемые снимки на время сессии.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging.config import get_logger
from db.models.agent_prompts import AgentPromptOverride
from prompts.catalog import PromptDefinition, PromptTexts, definitions, template_fields
from services.errors import ConflictError, NotFoundError, ValidationError

logger = get_logger("agent_prompts")

RECOVERY_DATA_KEYS = ("recovery_prompt", "recovery_notice")
RECOVERY_PROMPT_KEYS = ("message.recovered_answers", "message.revise_recovered_plan")


def definition(key: str) -> PromptDefinition:
    found = definitions().get(key)
    if found is None:
        raise NotFoundError("Сообщение отсутствует в каталоге Tracker")
    return found


async def load_prompt_texts(db: AsyncSession) -> PromptTexts:
    defaults = definitions()
    rows = (
        await db.scalars(
            sa.select(AgentPromptOverride)
            .where(
                AgentPromptOverride.key.in_(defaults),
            )
            .limit(len(defaults))
            .execution_options(populate_existing=True)
        )
    ).all()
    result = {key: entry.text for key, entry in defaults.items()}
    result.update({row.key: row.text for row in rows if row.text is not None})
    return result


def validate_text(entry: PromptDefinition, text: str) -> None:
    if not text.strip():
        raise ValidationError("Текст сообщения не может быть пустым")
    if not entry.variables:
        return
    try:
        fields = template_fields(text)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if fields != set(entry.variables):
        names = ", ".join(f"{{{name}}}" for name in entry.variables) or "нет переменных"
        raise ValidationError(f"Сохраните переменные шаблона: {names}. Другие переменные запрещены")


async def update_prompt(
    db: AsyncSession,
    *,
    key: str,
    text: str,
    revision: int,
    admin_id: uuid.UUID,
) -> None:
    validate_text(definition(key), text)
    values = {
        "text": text,
        "revision": revision + 1,
        "updated_by": admin_id,
        "updated_at": sa.func.now(),
    }
    query: sa.sql.dml.Insert | sa.sql.dml.Update
    if revision == 0:
        query = (
            insert(AgentPromptOverride)
            .values(key=key, **values)
            .on_conflict_do_nothing(
                index_elements=[AgentPromptOverride.key],
            )
        )
    else:
        query = (
            sa.update(AgentPromptOverride)
            .where(
                AgentPromptOverride.key == key,
                AgentPromptOverride.revision == revision,
            )
            .values(**values)
        )
    saved = await db.scalar(query.returning(AgentPromptOverride.key))
    if saved is None:
        raise ConflictError("Сообщение уже изменено. Обновите карточку перед сохранением")
    await db.commit()
    logger.info("agent_prompt_updated", key=key, admin_id=str(admin_id))


async def reset_prompt(db: AsyncSession, *, key: str, revision: int, admin_id: uuid.UUID) -> None:
    definition(key)
    reset = await db.scalar(
        sa.update(AgentPromptOverride)
        .where(
            AgentPromptOverride.key == key,
            AgentPromptOverride.revision == revision,
        )
        .values(text=None, revision=revision + 1, updated_by=admin_id, updated_at=sa.func.now())
        .returning(AgentPromptOverride.key)
    )
    if reset is None and (revision != 0 or await db.get(AgentPromptOverride, key) is not None):
        raise ConflictError("Сообщение уже изменено. Обновите карточку перед сбросом")
    await db.commit()
    logger.info("agent_prompt_reset", key=key, admin_id=str(admin_id))


def recovery_notice(
    checkpoint: Mapping[str, object], *, resolve: Callable[[str], str]
) -> str | None:
    """
    В новой сессии заново рендерим сохранённые данные её снимком инструкций.
    """
    spec = checkpoint.get("recovery_prompt")
    if isinstance(spec, dict):
        key, values = spec.get("key"), spec.get("values")
        if key in RECOVERY_PROMPT_KEYS and isinstance(values, dict):
            expected = definitions()[key].variables
            if set(values) == set(expected) and all(
                isinstance(value, str) for value in values.values()
            ):
                return resolve(key).format(**values)
    legacy = checkpoint.get("recovery_notice")
    return legacy if isinstance(legacy, str) else None
