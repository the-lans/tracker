"""
Ограниченный контекст задачи для перехода между native-историями SDK.
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.logs import NodeLog
from db.models.tasks import Task

HISTORY_ROWS = 30
HISTORY_CHARS = 100_000


async def handoff_context(db: AsyncSession, task: Task) -> str:
    query = sa.select(
        NodeLog.rendered_prompt,
        NodeLog.llm_output_text,
        NodeLog.user_input_text,
        NodeLog.status,
    ).where(NodeLog.task_id == task.id)
    if task.context_cleared_at is not None:
        query = query.where(NodeLog.started_at > task.context_cleared_at)
    rows = (await db.execute(query.order_by(NodeLog.started_at.desc()).limit(HISTORY_ROWS))).all()
    history = [
        {"prompt": row[0], "answer": row[1], "decision": row[2], "status": str(row[3])}
        for row in reversed(rows)
    ]
    goal = json.dumps(
        {"task": task.code, "title": task.title, "description": task.description},
        ensure_ascii=False,
    )
    return goal + "\n" + json.dumps(history, ensure_ascii=False)[-HISTORY_CHARS:]
