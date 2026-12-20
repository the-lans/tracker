"""Общая политика информационных инструментов для Claude и Codex."""

from __future__ import annotations

import re
from typing import Any

from clients.agent_permissions import ToolDecision
from prompts.agent import PLAN_MODE_WRITE_DENIED
from services.plan_shell import is_plan_shell_read, plan_shell_read_suggestion
from services.plan_tool_registry import INFORMATION_TOOLS, MIXED_TOOLS, MUTATING_TOOLS

PLAN_TOOL_UNKNOWN = "Для этой операции требуется подтверждение пользователя в Tracker."
PLAN_ARGUMENTS_UNVERIFIED = (
    "Тип действия нельзя определить автоматически; требуется подтверждение в Tracker."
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
_TEST_TOOLS = frozenset(
    f"mcp__tracker-tests__{operation}"
    for operation in (
        "prepare_environment",
        "cleanup_environment",
        "run_check",
        "run_ci",
        "run_command",
        "stop_check",
    )
)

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
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED, requires_approval=True)
    if name == "mcp__grafana__grafana_api_request":
        endpoint = arguments.get("endpoint")
        if (
            arguments.get("method", "GET") == "GET"
            and not arguments.get("headers")
            and isinstance(endpoint, str)
            and _GRAFANA_READ_ENDPOINT.fullmatch(endpoint) is not None
        ):
            return ToolDecision(True)
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED, requires_approval=True)
    if name in _READ_TOOLS or name in INFORMATION_TOOLS or name in _TEST_TOOLS:
        return ToolDecision(True)
    if name == "Bash":
        if is_plan_shell_read(arguments.get("command")):
            return ToolDecision(True)
        suggested = plan_shell_read_suggestion(arguments.get("command"))
        if suggested is not None:
            return ToolDecision(
                False,
                "Для чтения Git повторите команду с защитными флагами:\n" + suggested,
            )
        message = PLAN_ARGUMENTS_UNVERIFIED
        command = arguments.get("command")
        if isinstance(command, str) and command.lstrip().startswith("git "):
            message += (
                " Для чтения Git разрешён префикс "
                "git --no-pager --no-optional-locks -c core.fsmonitor=false; "
                "для diff/show/log также нужны --no-ext-diff --no-textconv."
            )
        return ToolDecision(False, message, requires_approval=True)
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
        return ToolDecision(False, PLAN_ARGUMENTS_UNVERIFIED, requires_approval=True)
    return ToolDecision(False, PLAN_TOOL_UNKNOWN, requires_approval=True)
