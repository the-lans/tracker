"""Общая политика информационных инструментов для Claude и Codex."""

from __future__ import annotations

import re
from typing import Any

from clients.agent_permissions import ToolDecision
from prompts.agent import PLAN_MODE_WRITE_DENIED
from services.plan_shell import is_plan_shell_read
from services.plan_tool_registry import INFORMATION_TOOLS, MIXED_TOOLS, MUTATING_TOOLS

PLAN_TOOL_UNKNOWN = (
    "Инструмент пока не классифицирован для планирования. "
    "Это не подтверждение изменения данных; требуется проверка политики Tracker."
)
PLAN_ARGUMENTS_UNVERIFIED = (
    "Безопасность аргументов этой операции для планирования не подтверждена. "
    "Разрешены только проверенные операции чтения; не меняйте инструмент для обхода отказа."
)
_READ_TOOLS = frozenset(
    {
        "Read",
        "Glob",
        "Grep",
        "WebSearch",
        "WebFetch",
        "ListMcpResourcesTool",
        "ReadMcpResourceTool",
        "list_mcp_resources",
        "list_mcp_resource_templates",
        "read_mcp_resource",
    }
)
_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"})

_BROWSER_OUTPUT_TOOLS = frozenset(
    {
        "mcp__playwright__browser_console_messages",
        "mcp__playwright__browser_find",
        "mcp__playwright__browser_network_requests",
        "mcp__playwright__browser_network_request",
        "mcp__playwright__browser_take_screenshot",
        "mcp__playwright__browser_snapshot",
    }
)
_GRAFANA_ROUTING_READS = frozenset(
    {
        "get_notification_policies",
        "get_contact_points",
        "get_contact_point",
        "get_time_intervals",
        "get_time_interval",
    }
)
_GRAFANA_READ_ENDPOINT = re.compile(
    r"/api/(?:health|org|search|datasources(?:/uid/[A-Za-z0-9_-]+)?"
    r"|dashboards/uid/[A-Za-z0-9_-]+)\Z"
)


def plan_tool_permission(name: str, arguments: dict[str, Any]) -> ToolDecision:
    """Классификация без БД, сети, открытия соединений и повторов."""
    if name in _BROWSER_OUTPUT_TOOLS and "filename" in arguments:
        return ToolDecision(
            False,
            "В режиме планирования не задавайте filename: верните данные в ответе "
            "или используйте штатный каталог результатов для снимка. "
            "Произвольная запись в рабочий каталог запрещена.",
        )
    if name == "mcp__grafana__alerting_manage_routing":
        operation = arguments.get("operation")
        if isinstance(operation, str) and operation in _GRAFANA_ROUTING_READS:
            return ToolDecision(True)
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED)
    if name == "mcp__grafana__grafana_api_request":
        endpoint = arguments.get("endpoint")
        if (
            arguments.get("method", "GET") == "GET"
            and not arguments.get("headers")
            and isinstance(endpoint, str)
            and _GRAFANA_READ_ENDPOINT.fullmatch(endpoint) is not None
        ):
            return ToolDecision(True)
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED)
    if name in _READ_TOOLS or name in INFORMATION_TOOLS:
        return ToolDecision(True)
    if name == "Bash":
        if is_plan_shell_read(arguments.get("command")):
            return ToolDecision(True)
        message = PLAN_ARGUMENTS_UNVERIFIED
        command = arguments.get("command")
        if isinstance(command, str) and command.lstrip().startswith("git "):
            message += (
                " Для чтения Git разрешён префикс "
                "git --no-pager --no-optional-locks -c core.fsmonitor=false; "
                "для diff/show/log также нужны --no-ext-diff --no-textconv."
            )
        return ToolDecision(False, message)
    if name == "write_stdin":
        if arguments.get("chars", "") == "":
            return ToolDecision(True)
        return ToolDecision(False, PLAN_MODE_WRITE_DENIED)
    if name == "mcp__tracker-git__check_access":
        if arguments.get("capability", "git") in ("git", "merge_request"):
            return ToolDecision(True)
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED)
    if name in _WRITE_TOOLS or name in MUTATING_TOOLS:
        return ToolDecision(False, PLAN_MODE_WRITE_DENIED)
    if name in MIXED_TOOLS:
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED)
    return ToolDecision(False, PLAN_TOOL_UNKNOWN)
