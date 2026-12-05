"""
Постраничный журнал конкретного хода с обычной проверкой доступа к задаче.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_current_user
from api.tasks.common import TASKS_PREFIX, TASKS_TAGS, get_task_or_404
from db.models.logs import NodeLog
from db.models.users import User
from db.session import get_session
from services.agent_activity import read_activity
from services.errors import NotFoundError

router = APIRouter(prefix=TASKS_PREFIX, tags=TASKS_TAGS)


@router.get("/{task_id}/node-logs/{node_log_id}/activity")
async def get_node_activity(
    task_id: uuid.UUID,
    node_log_id: uuid.UUID,
    db_session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[User, Depends(get_current_user)],
    after: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    await get_task_or_404(db_session, task_id, current_user)
    node = await db_session.get(NodeLog, node_log_id)
    if node is None or node.task_id != task_id:
        raise NotFoundError("Шаг не найден у этой задачи")
    return await read_activity(db_session, node=node, after=after)
