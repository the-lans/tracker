"""
Сроки из админки: отбор копии без удаления данных работающего сервера.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from db.models.chat_activity import ChatActivityJournal
from db.models.chats import Chat, ChatMessage, ExpiredSlackThread, SlackEvent
from db.models.enums import ParentSummaryStatus, TaskStatus
from db.models.logs import AppLog
from db.models.settings import SystemSettings
from db.models.tasks import Task, TaskParentSummary
from db.models.test_runs import TestRun
from db.models.users import User
from services.chat_generation_control import ACTIVE_GENERATION
from services.chat_retention import (
    ARTIFACT_RETENTION_DAYS,
    expired_event_conditions,
    retention_days,
)
from services.ci_log_files import log_relative
from services.log_rotation import LOG_ARCHIVE_RETENTION_DAYS
from services.slack_event_queue import SlackEventStatus
from services.task_codes import validate_task_code
from services.test_log_retention import expired_task_conditions
from services.test_run_results import ACTIVE_RUN_STATUSES

SETTING_NAMES = (
    "task_session_retention_days",
    "chat_session_retention_days",
    "chat_history_retention_days",
    "session_temp_retention_hours",
    "app_logs_retention_days",
    "test_logs_retention_hours",
    "chat_hidden_direct_retention_days",
    "chat_hidden_thread_retention_days",
)


def expired(at: datetime | None, days: int, now: datetime) -> bool:
    return bool(days and at is not None and at < now - timedelta(days=days))


def sql(statement: Any) -> str:
    dialect = PGDialect()  # type: ignore[no-untyped-call]
    compiled = str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
    # pg_dump очищает search_path; квалифицируем целевую таблицу явно.
    name = dialect.identifier_preparer.quote(statement.table.name)
    for prefix in ("UPDATE ", "INSERT INTO "):
        if compiled.startswith(prefix + name + " "):
            return prefix + "public." + compiled[len(prefix) :] + ";\n"
    raise ValueError("Неподдерживаемая команда восстановления retention")


@dataclass
class Redaction:
    match_column: str
    match_value: str
    replacements: dict[str, str | None]


@dataclass(kw_only=True)
class RetentionPlan:
    now: datetime
    settings: dict[str, int]
    paths: dict[str, list[str]] = field(default_factory=dict)
    row_ids: dict[str, set[Any]] = field(default_factory=dict)
    statements: list[str] = field(default_factory=list)
    count_adjustments: dict[str, int] = field(default_factory=dict)
    redactions: dict[str, list[Redaction]] = field(default_factory=dict)
    file_cutoffs: dict[str, dict[str, float]] = field(default_factory=dict)
    protected_paths: dict[str, list[str]] = field(default_factory=dict)

    def omit(self, component: str, path: str) -> None:
        self.paths.setdefault(component, []).append(path)

    def manifest(self) -> dict[str, Any]:
        return {
            "as_of": self.now.isoformat(),
            "settings": self.settings,
            "expired_paths": self.paths,
            "expired_rows": {table: len(ids) for table, ids in self.row_ids.items()},
            "redacted_rows": {table: len(rows) for table, rows in self.redactions.items()},
            "file_cutoffs": self.file_cutoffs,
        }


async def load_retention(connection: AsyncConnection, now: datetime) -> RetentionPlan:
    columns = [SystemSettings.__table__.c[name] for name in SETTING_NAMES]
    settings = (await connection.execute(sa.select(*columns))).mappings().first()
    values = {
        column.name: int(settings[column.name] if settings else column.default.arg)
        for column in columns
    }
    values["chat_artifact_retention_days"] = retention_days(
        "CHAT_ARTIFACT_RETENTION_DAYS", ARTIFACT_RETENTION_DAYS
    )
    values["log_archive_retention_days"] = LOG_ARCHIVE_RETENTION_DAYS
    plan = RetentionPlan(now=now, settings=values)
    await _tasks(connection, plan)
    await _chats(connection, plan)
    await _test_logs(connection, plan)
    if days := values["chat_history_retention_days"]:
        plan.row_ids["slack_events"] = set(
            await connection.scalars(
                sa.select(SlackEvent.event_id).where(
                    SlackEvent.status.in_((SlackEventStatus.DONE, SlackEventStatus.FAILED)),
                    SlackEvent.created_at < now - timedelta(days=days),
                )
            )
        )
    plan.row_ids["app_logs"] = set(
        await connection.scalars(
            sa.select(AppLog.id).where(
                AppLog.created_at < now - timedelta(days=values["app_logs_retention_days"])
            )
        )
    )
    return plan


async def _tasks(connection: AsyncConnection, plan: RetentionPlan) -> None:
    busy = set(
        await connection.scalars(
            sa.select(TestRun.task_id).where(
                sa.or_(TestRun.status.in_(ACTIVE_RUN_STATUSES), TestRun.cleanup_status != "done")
            )
        )
    )
    busy.update(
        await connection.scalars(
            sa.select(TaskParentSummary.parent_task_id)
            .join(Task, Task.id == TaskParentSummary.child_task_id)
            .where(
                TaskParentSummary.status == ParentSummaryStatus.PENDING,
                Task.status == TaskStatus.IN_PROGRESS,
            )
        )
    )
    rows = (
        await connection.execute(
            sa.select(
                Task.id,
                Task.code,
                Task.status,
                Task.finished_at,
                Task.archived_at,
                Task.occupies_slot,
                Task.chat_active,
                User.cleanup_repos_after_days,
                User.artifacts_retention_days,
            ).join(User, User.id == Task.created_by)
        )
    ).mappings()
    for row in rows:
        if row["id"] in busy or row["occupies_slot"] or row["chat_active"]:
            continue
        code = validate_task_code(row["code"])
        archived = row["status"] == TaskStatus.ARCHIVED
        if archived and expired(
            row["archived_at"], plan.settings["task_session_retention_days"], plan.now
        ):
            plan.omit("claude_sessions", code)
            plan.statements.append(
                sql(
                    sa.update(Task)
                    .where(Task.id == row["id"])
                    .values(
                        session_id=None,
                        session_cleaned_at=plan.now,
                        context_cleared_at=plan.now,
                        updated_at=Task.updated_at,
                    )
                )
            )
        # Срок сам по себе не доказывает публикацию работы. Репозитории исключает
        # физическая безопасная очистка; оставшиеся локальные данные входят в копию.
        if archived and expired(row["finished_at"], row["artifacts_retention_days"], plan.now):
            plan.omit("user_files", code)
            plan.statements.append(
                sql(
                    sa.update(Task)
                    .where(Task.id == row["id"])
                    .values(artifacts_cleaned_at=plan.now, updated_at=Task.updated_at)
                )
            )


async def _chats(connection: AsyncConnection, plan: RetentionPlan) -> None:
    rows = (
        await connection.execute(
            sa.select(
                Chat.id,
                Chat.user_id,
                Chat.updated_at,
                Chat.hidden,
                Chat.hidden_at,
                Chat.slack_thread_ts,
                Chat.slack_team_id,
                Chat.slack_channel_id,
                Chat.prompt_attachments,
                Chat.draft_attachments,
                Chat.generation_status,
                Chat.delivery_status,
                sa.or_(
                    sa.func.length(sa.func.trim(Chat.draft)) > 0,
                    sa.func.jsonb_array_length(Chat.draft_attachments) > 0,
                ).label("draft"),
                sa.or_(
                    sa.func.length(sa.func.trim(Chat.reply_prompt)) > 0,
                    sa.func.jsonb_array_length(Chat.prompt_attachments) > 0,
                ).label("prompt"),
            )
        )
    ).mappings()
    removed: set[uuid.UUID] = set()
    hidden_messages: set[uuid.UUID] = set()
    for row in rows:
        if row["generation_status"] in ACTIVE_GENERATION or row["delivery_status"] in (
            "sending",
            "unknown",
        ):
            continue
        identifier = row["id"]
        hidden_thread = (
            row["hidden"]
            and row["slack_thread_ts"]
            and expired(
                row["hidden_at"], plan.settings["chat_hidden_thread_retention_days"], plan.now
            )
        )
        visible_old = (
            not row["hidden"]
            and not row["draft"]
            and not row["prompt"]
            and expired(row["updated_at"], plan.settings["chat_history_retention_days"], plan.now)
        )
        remove_chat = bool(hidden_thread or visible_old)
        direct_cutoff = (
            plan.now - timedelta(days=plan.settings["chat_hidden_direct_retention_days"])
            if row["hidden"] and not row["slack_thread_ts"]
            else None
        )
        if (
            (remove_chat or direct_cutoff is not None)
            and row["slack_team_id"]
            and row["slack_channel_id"]
        ):
            await _redact_events(connection, plan, row, direct_cutoff)
        # Черновик и его вложения сохраняются отдельно от устаревшей SDK-сессии.
        session_old = expired(
            row["updated_at"], plan.settings["chat_session_retention_days"], plan.now
        )
        if remove_chat:
            removed.add(identifier)
            await _remember_thread(connection, plan, row)
        if direct_cutoff is not None:
            old = await _trim_hidden(connection, plan, row, direct_cutoff)
            hidden_messages.update(old)
            if old:
                session_old = True
        if session_old or remove_chat:
            plan.omit("claude_sessions", f"chats/{identifier}")
            for prefix in ("chats/sessions", "chat-project/workspaces"):
                plan.omit("task_repos", f"{prefix}/{identifier}")
            if not remove_chat:
                plan.statements.append(
                    sql(
                        sa.update(Chat)
                        .where(Chat.id == identifier)
                        .values(
                            session_id=None, session_system_prompt=None, updated_at=Chat.updated_at
                        )
                    )
                )
        artifacts_old = (
            not row["hidden"]
            and not row["draft"]
            and not row["prompt"]
            and expired(row["updated_at"], plan.settings["chat_artifact_retention_days"], plan.now)
        )
        if artifacts_old or remove_chat:
            plan.omit("user_files", f"chats/{identifier}")
            if not remove_chat:
                plan.redactions.setdefault("chat_messages", []).append(
                    Redaction("chat_id", str(identifier), {"attachments": "[]"})
                )
    plan.row_ids["chats"] = removed
    plan.row_ids["chat_messages"] = hidden_messages


async def _redact_events(
    connection: AsyncConnection, plan: RetentionPlan, row: RowMapping, cutoff: datetime | None
) -> None:
    event_ids = await connection.scalars(
        sa.select(SlackEvent.event_id).where(
            *expired_event_conditions(
                user_id=row["user_id"],
                chat_id=row["id"],
                team_id=row["slack_team_id"],
                channel_id=row["slack_channel_id"],
                thread_ts=row["slack_thread_ts"],
                cutoff=cutoff,
            )
        )
    )
    plan.redactions.setdefault("slack_events", []).extend(
        Redaction(
            "event_id",
            event_id,
            {
                "payload": "{}",
                "error": None,
                "status": SlackEventStatus.DONE,
                "next_retry_at": None,
            },
        )
        for event_id in event_ids
    )


async def _remember_thread(
    connection: AsyncConnection, plan: RetentionPlan, row: RowMapping
) -> None:
    if row["slack_team_id"] and row["slack_channel_id"] and row["slack_thread_ts"]:
        existing = await connection.scalar(
            sa.select(ExpiredSlackThread.user_id).where(
                ExpiredSlackThread.user_id == row["user_id"],
                ExpiredSlackThread.team_id == row["slack_team_id"],
                ExpiredSlackThread.channel_id == row["slack_channel_id"],
                ExpiredSlackThread.thread_ts == row["slack_thread_ts"],
            )
        )
        if existing is None:
            plan.statements.append(
                sql(
                    insert(ExpiredSlackThread)
                    .values(
                        user_id=row["user_id"],
                        team_id=row["slack_team_id"],
                        channel_id=row["slack_channel_id"],
                        thread_ts=row["slack_thread_ts"],
                        hidden_at=row["hidden_at"] if row["hidden"] else None,
                    )
                    .on_conflict_do_nothing()
                )
            )
            plan.count_adjustments["expired_slack_threads"] = (
                plan.count_adjustments.get("expired_slack_threads", 0) + 1
            )


async def _trim_hidden(
    connection: AsyncConnection, plan: RetentionPlan, row: RowMapping, cutoff: datetime
) -> set[uuid.UUID]:
    identifier = row["id"]
    # Барьер нужен даже для пустого чата: позднее событие не должно
    # возвращать историю, исключённую из резервной копии.
    plan.statements.append(
        sql(
            sa.update(Chat)
            .where(Chat.id == identifier)
            .values(
                history_cleared_at=sa.func.greatest(Chat.history_cleared_at, cutoff),
                updated_at=Chat.updated_at,
            )
        )
    )
    stamp = sa.case(
        (ChatMessage.slack_ts.is_not(None), ChatMessage.created_at),
        else_=ChatMessage.received_at,
    )
    old = set(
        await connection.scalars(
            sa.select(ChatMessage.id).where(ChatMessage.chat_id == identifier, stamp <= cutoff)
        )
    )
    root = f"chats/{identifier}"
    plan.file_cutoffs.setdefault("user_files", {})[root] = cutoff.timestamp()
    for path in [*row["prompt_attachments"], *row["draft_attachments"]]:
        plan.protected_paths.setdefault("user_files", []).append(f"{root}/{path}")
    attachments = await connection.scalars(
        sa.select(ChatMessage.attachments).where(ChatMessage.chat_id == identifier, stamp > cutoff)
    )
    for group in attachments:
        for item in group:
            path = PurePosixPath(item.get("path", ""))
            if str(path) != "." and not path.is_absolute() and ".." not in path.parts:
                plan.protected_paths.setdefault("user_files", []).append(f"{root}/{path}")
    plan.row_ids.setdefault("chat_activity_journals", set()).update(
        await connection.scalars(
            sa.select(ChatActivityJournal.generation_id).where(
                ChatActivityJournal.chat_id == identifier,
                ChatActivityJournal.created_at <= cutoff,
            )
        )
    )
    if old:
        plan.redactions.setdefault("chat_messages", []).append(
            Redaction("chat_id", str(identifier), {"rendered_prompt": None})
        )
        plan.redactions.setdefault("chats", []).append(
            Redaction(
                "id",
                str(identifier),
                {
                    "generation_input_encrypted": None,
                    "generation_prompt": None,
                    "session_system_prompt": None,
                },
            )
        )
        plan.statements.append(
            sql(
                sa.update(ChatMessage)
                .where(ChatMessage.chat_id == identifier)
                .values(rendered_prompt=None)
            )
        )
    return old


async def _test_logs(connection: AsyncConnection, plan: RetentionPlan) -> None:
    hours = plan.settings["test_logs_retention_hours"]
    if hours == 0:
        return
    cutoff = plan.now - timedelta(hours=hours)
    rows = (
        await connection.execute(
            sa.select(
                TestRun.id,
                Task.code,
                TestRun.attempts,
            )
            .join(Task, Task.id == TestRun.task_id)
            .where(
                *expired_task_conditions(cutoff),
                TestRun.finished_at < cutoff,
                TestRun.status.in_(
                    ("passed", "failed", "cancelled", "timed_out", "ci_error", "check_error")
                ),
                TestRun.cleanup_status == "done",
                TestRun.logs_cleaned_at.is_(None),
            )
        )
    ).mappings()
    for row in rows:
        attempts = [dict(attempt, log_artifact=None) for attempt in (row["attempts"] or [])]
        plan.redactions.setdefault("test_runs", []).append(
            Redaction(
                "id",
                str(row["id"]),
                {
                    "logs": "",
                    "log_artifact": None,
                    "logs_cleaned_at": plan.now.isoformat(),
                    "attempts": json.dumps(attempts),
                },
            )
        )
        for number in range(1, len(attempts) + 2):
            plan.omit(
                "user_files",
                validate_task_code(row["code"]) + "/" + log_relative(row["id"], number),
            )
