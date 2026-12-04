"""Файлы рабочих шаблонов репозиториев для задач и чатов."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.repositories import Repository, Template
from services.errors import ValidationError

_JSON_INDENT = 2


def _safe_relative_path(raw_path: str) -> PurePosixPath:
    path = PurePosixPath(raw_path)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValidationError(f"Недопустимый путь файла шаблона: {raw_path!r}")
    return path


def _serialize_template_file(content: object) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, indent=_JSON_INDENT)


def write_template_files(root: Path, files: dict[str, object]) -> list[str]:
    """
    Пишет файлы шаблона в корень рабочей директории; существующие файлы не трогает.

    Повторная подготовка не затирает то, что
    успел изменить агент. Возвращает список реально записанных путей.
    """
    written: list[str] = []
    for raw_path, content in files.items():
        relative_path = _safe_relative_path(raw_path)
        target = root / relative_path
        if not target.resolve().is_relative_to(root.resolve()):
            raise ValidationError(f"Путь файла шаблона выходит за рабочий каталог: {raw_path!r}")
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_serialize_template_file(content))
        written.append(str(relative_path))
    return written


async def load_repository_templates(
    db_session: AsyncSession,
    repositories: list[Repository],
) -> list[Template]:
    template_ids = [repo.default_template_id for repo in repositories if repo.default_template_id]
    if not template_ids:
        return []
    stmt = sa.select(Template).where(Template.id.in_(template_ids))
    templates = (await db_session.execute(stmt)).scalars().all()
    templates_by_id = {template.id: template for template in templates}
    # Порядок — как у репозиториев: при совпадении путей побеждает первый.
    return [templates_by_id[template_id] for template_id in dict.fromkeys(template_ids)]
