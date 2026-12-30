"""
Очистка рабочей директории репозиториев (раздел 14.2, 14.3 ТЗ, правило 5):
кнопкой «Очистить репозитории» или по сроку автора (`services/task_archive.py`).

Удаляется корень задачи в volume `task_repos` — клоны репозиториев, файлы
шаблонов и профили MCP-инструментов (раздел 10.3). Пользовательские файлы
задачи живут в отдельном volume `user_files` и сюда не входят (раздел 14.3).
Перезапуск задачи из `failed` после очистки склонирует репозитории заново
(`services/task_workspace.py::prepare_task_workspace`).

Пока сессия задачи пересказывает историю для дочерней задачи (ответвление
сессии работает в её директории, `services/parent_summary.py`), очистка
запрещена.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa

from app_logging.config import get_logger
from db.models.tasks import Task
from db.models.test_runs import TestRun
from db.queries.parent_summaries import summary_in_progress
from services.errors import ConflictError
from services.repository_cleanup_safety import remove_published_clones
from services.task_passes import remove_directory
from services.task_status import FINISHED_STATUSES, lock_task
from services.task_workspace import task_root
from services.test_runs import ACTIVE_STATUSES

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("task_cleanup")

# Раздел 14.3: только завершённый прогон (в том числе в архиве) — у задачи
# нет живой сессии.
CLEANABLE_STATUSES = FINISHED_STATUSES


async def cleanup_task_repositories(
    db_session: AsyncSession,
    *,
    task: Task,
    repos_root: Path,
    preserve_unpublished: bool = False,
) -> None:
    """
    Удаляет рабочую директорию задачи и отмечает `tasks.repo_cleaned_at`.

    Повторный вызов безопасен: отсутствующая директория — не ошибка.
    """
    # Строка задачи блокируется до коммита: «Перезапустить» ставит воркер в
    # очередь, не меняя статус, — его захват (`UPDATE ... WHERE status`)
    # дождётся конца очистки, и клонирование не пойдёт параллельно с удалением.
    locked = await lock_task(db_session, task.id)
    if locked is None or locked.status not in CLEANABLE_STATUSES:
        raise ConflictError("Очистить репозитории можно только у завершённой или упавшей задачи")
    if locked.chat_active or locked.occupies_slot:
        raise ConflictError("Дождитесь завершения активного чата или сессии задачи")
    pending_checks = await db_session.scalar(
        sa.select(TestRun.id)
        .where(
            TestRun.task_id == locked.id,
            sa.or_(TestRun.status.in_(ACTIVE_STATUSES), TestRun.cleanup_status != "done"),
        )
        .limit(1)
    )
    if pending_checks is not None:
        raise ConflictError("Дождитесь завершения проверок и очистки их окружений")
    if await summary_in_progress(db_session, locked.id):
        raise ConflictError(
            "Сессия задачи сейчас пересказывает историю для дочерней задачи — "
            "очистите репозитории после того, как пересказ будет готов",
        )
    root = task_root(repos_root, task)
    if preserve_unpublished:
        await remove_published_clones(db_session, locked, root)
    else:
        await remove_directory(root)
    task.repo_cleaned_at = datetime.now(UTC)
    await db_session.commit()
    logger.info("task_repositories_cleaned", task_id=str(task.id), path=str(root))
