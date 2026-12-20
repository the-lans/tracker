"""ORM-модели (раздел 3 ТЗ).

Импорт всех модулей ниже обязателен здесь (а не только внутри самих
модулей) — это регистрирует их таблицы в ``Base.metadata`` для Alembic
autogenerate (см. ``alembic/env.py``) и для тестовой фикстуры
``run_migrations``.

Модели сознательно не объявляют ``relationship()`` — на этом этапе (раздел 3,
данные без сервисного слоя поверх них) шаблоны обращения к связанным
сущностям ещё не определены; сервисы читают/пишут через явные ``select()``
по внешним ключам. ``relationship()`` добавляется точечно там, где реальный
сервисный код будет в этом нуждаться, а не заранее.
"""

from __future__ import annotations

from db.models.activity import AgentActivityEvent, AgentActivityJournal, AgentActivityUsage
from db.models.agent_prompts import AgentPromptOverride
from db.models.backups import BackupRun
from db.models.categories import TaskCategory, TaskCategoryLibraryPrompt
from db.models.chat_activity import ChatActivityEvent, ChatActivityJournal
from db.models.chats import Chat, ChatMessage, SlackConnection, SlackEvent
from db.models.daily import (
    DailyEvent,
    DailyPlan,
    DailyPlanTemplate,
    GoogleCalendarConnection,
    TaskDayMark,
)
from db.models.docker_images import DockerImageState
from db.models.env_vars import EnvVariable, TaskEnvVariable
from db.models.events import Event
from db.models.knowledge import KnowledgeEntry, KnowledgeSection, KnowledgeVersion
from db.models.llm import LlmAccount
from db.models.logs import AppLog, NodeLog
from db.models.mcp import McpServer
from db.models.notifications import PushSubscription
from db.models.periodic import PeriodicTask
from db.models.pipelines import Node, Pipeline, TaskNode
from db.models.prompts import TaskLibraryPrompt, TaskManualRequestQueue
from db.models.repositories import GitCredential, Repository, Template, TemplateMcpServer
from db.models.session_events import TaskSessionEvent
from db.models.settings import SystemSettings
from db.models.tasks import Task, TaskParentSummary, TaskRepository
from db.models.test_runs import TestRun
from db.models.token_usage import TokenUsageEvent
from db.models.twg import TwgConnection
from db.models.users import AllowedEmail, User

__all__ = [
    "TokenUsageEvent",
    "DockerImageState",
    "ChatActivityEvent",
    "ChatActivityJournal",
    "AgentActivityEvent",
    "AgentActivityJournal",
    "AgentActivityUsage",
    "AgentPromptOverride",
    "Chat",
    "ChatMessage",
    "SlackConnection",
    "SlackEvent",
    "TwgConnection",
    "TestRun",
    "AllowedEmail",
    "AppLog",
    "BackupRun",
    "DailyEvent",
    "DailyPlan",
    "DailyPlanTemplate",
    "EnvVariable",
    "Event",
    "LlmAccount",
    "McpServer",
    "Node",
    "NodeLog",
    "PeriodicTask",
    "Pipeline",
    "PushSubscription",
    "GitCredential",
    "KnowledgeEntry",
    "KnowledgeSection",
    "KnowledgeVersion",
    "GoogleCalendarConnection",
    "Repository",
    "SystemSettings",
    "Task",
    "TaskCategory",
    "TaskCategoryLibraryPrompt",
    "TaskDayMark",
    "TaskSessionEvent",
    "TaskEnvVariable",
    "TaskLibraryPrompt",
    "TaskManualRequestQueue",
    "TaskNode",
    "TaskParentSummary",
    "TaskRepository",
    "Template",
    "TemplateMcpServer",
    "User",
]
