"""
Политика исследования: информационные вызовы и защита от изменения данных.
"""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import ClaudeAgentOptions, PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext

from clients.agent_client import ClientCallbacks
from clients.claude_agent import TrackerSdkClient
from clients.runtime_factory import RuntimeFactory
from prompts.agent import (
    CONTEXT_ONLY_TOOL_DENIED,
    PLAN_ACCEPTED_TOOL_DENIED,
    PLAN_MODE_WRITE_DENIED,
)
from services.plan_mode import _PermissionCallback
from services.plan_tools import PLAN_ARGUMENTS_UNVERIFIED, PLAN_TOOL_UNKNOWN, plan_tool_permission


class TestPlanningReads:
    @pytest.mark.parametrize("provider", ["claude", "codex"])
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("Read", {"file_path": "README.md"}),
            ("WebSearch", {"query": "документация"}),
            ("list_mcp_resources", {}),
            ("read_mcp_resource", {"server": "context7", "uri": "docs://example"}),
            ("ReadMcpResourceTool", {"server": "context7", "uri": "docs://example"}),
            ("WebFetch", {"url": "https://example.com"}),
            ("Bash", {"command": "rg --files master-api; sed -n '1,100p' README.md"}),
            ("Bash", {"command": "cat README.md; command -v go; test -f go.mod"}),
            ("Bash", {"command": 'for tool in go gcc; do command -v "$tool" || true; done'}),
            ("write_stdin", {"session_id": 1, "chars": ""}),
            ("mcp__tracker-knowledge__list", {}),
            ("mcp__tracker-knowledge__read", {"entry_id": "id"}),
            ("mcp__tracker-git__repositories", {}),
            ("mcp__tracker-git__check_access", {"capability": "git"}),
            ("mcp__tracker-git__check_access", {"capability": "merge_request"}),
            ("mcp__tracker-tests__get_check_result", {"run_id": "id"}),
            ("mcp__tracker-tests__read_check_log", {"run_id": "id"}),
            ("mcp__tracker-tests__run_command", {}),
            ("mcp__tracker-tests__run_check", {}),
            ("mcp__tracker-tests__run_ci", {}),
            ("mcp__tracker-tests__prepare_environment", {}),
            ("mcp__tracker-tests__cleanup_environment", {}),
            ("mcp__tracker-tests__stop_check", {}),
            ("Bash", {"command": "nl -ba README.md | sed -n '20,80p'\nrg -n timeout ."}),
            ("mcp__atlassian__jira_get_issue", {"issue_key": "RR-21934"}),
            ("mcp__atlassian__confluence_get_page", {"page_id": "id"}),
            ("mcp__gitlab__get_file_contents", {"file_path": "README.md"}),
            ("mcp__gitlab__get_pipeline_test_report", {}),
            ("mcp__grafana__query_prometheus", {"expr": "up"}),
            ("mcp__context7__query-docs", {"query": "документация"}),
            ("mcp__playwright__browser_snapshot", {}),
            ("mcp__playwright__browser_take_screenshot", {"scale": "css"}),
            ("mcp__grafana__alerting_manage_routing", {"operation": "get_contact_points"}),
            ("mcp__grafana__grafana_api_request", {"endpoint": "/api/health"}),
            ("mcp__gitlab__validate_ci_lint", {"project_id": "33", "content": "stages: []"}),
        ],
    )
    async def test_both_providers(
        self,
        planning_permissions: _PermissionCallback,
        provider: str,
        tool: str,
        arguments: dict[str, Any],
    ) -> None:
        callback = planning_permissions.can_use_tool
        if provider == "codex":
            factory = RuntimeFactory(
                TrackerSdkClient(options=ClaudeAgentOptions(can_use_tool=callback)),
                ClientCallbacks(),
            )
            if tool == "Bash":
                tool, arguments = "exec_command", {"cmd": arguments["command"]}
            assert (await factory.authorize(tool, arguments)).allow
        else:
            assert (await callback(tool, arguments, ToolPermissionContext())).behavior == "allow"


class TestPlanningDenials:
    @pytest.mark.parametrize("provider", ["claude", "codex"])
    async def test_git_read_suggestion_without_question(
        self,
        planning_permissions: _PermissionCallback,
        monkeypatch: pytest.MonkeyPatch,
        provider: str,
    ) -> None:
        approval = AsyncMock()
        monkeypatch.setattr(_PermissionCallback, "_approve_action", approval)
        command = "git status --short; cat README.md; command -v go"
        if provider == "codex":
            factory = RuntimeFactory(
                TrackerSdkClient(
                    options=ClaudeAgentOptions(can_use_tool=planning_permissions.can_use_tool)
                ),
                ClientCallbacks(),
            )
            codex_decision = await factory.authorize("exec_command", {"cmd": command})
            assert not codex_decision.allow
            suggested = codex_decision.message.split("\n", 1)[1]
            assert (await factory.authorize("exec_command", {"cmd": suggested})).allow
        else:
            callback = planning_permissions.can_use_tool
            claude_decision = await callback("Bash", {"command": command}, ToolPermissionContext())
            assert isinstance(claude_decision, PermissionResultDeny)
            suggested = claude_decision.message.split("\n", 1)[1]
            assert (
                await callback("Bash", {"command": suggested}, ToolPermissionContext())
            ).behavior == "allow"
        approval.assert_not_awaited()

    @pytest.mark.parametrize(
        ("tool", "arguments", "message"),
        [
            ("Write", {"file_path": "x"}, PLAN_MODE_WRITE_DENIED),
            ("mcp__tracker-knowledge__write", {}, PLAN_MODE_WRITE_DENIED),
            ("mcp__tracker-git__push", {}, PLAN_MODE_WRITE_DENIED),
            ("mcp__tracker-git__fetch", {}, PLAN_MODE_WRITE_DENIED),
            ("mcp__atlassian__jira_update_issue", {}, PLAN_MODE_WRITE_DENIED),
            ("mcp__gitlab__play_pipeline_job", {}, PLAN_MODE_WRITE_DENIED),
            ("mcp__playwright__browser_evaluate", {}, PLAN_MODE_WRITE_DENIED),
            ("mcp__grafana__grafana_api_request", {"method": "POST"}, PLAN_ARGUMENTS_UNVERIFIED),
            (
                "mcp__dbhub-prod__execute_sql_shop_prod",
                {"sql": "DELETE FROM x"},
                PLAN_ARGUMENTS_UNVERIFIED,
            ),
            ("mcp__tracker-git__check_access", {"capability": "push"}, PLAN_ARGUMENTS_UNVERIFIED),
            ("Bash", {"command": "cat README.md; touch hidden"}, PLAN_ARGUMENTS_UNVERIFIED),
            ("Bash", {"command": "sed -n '1p' -f commands README.md"}, PLAN_ARGUMENTS_UNVERIFIED),
            ("mcp__unknown__get_file_contents", {}, PLAN_TOOL_UNKNOWN),
            ("mcp__tracker-tests__profiles_extra", {}, PLAN_TOOL_UNKNOWN),
            ("Agent", {}, PLAN_TOOL_UNKNOWN),
        ],
    )
    async def test_reasons(
        self,
        planning_permissions: _PermissionCallback,
        tool: str,
        arguments: dict[str, Any],
        message: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        approval = AsyncMock(return_value=PermissionResultDeny(message=message, interrupt=False))
        monkeypatch.setattr(_PermissionCallback, "_approve_action", approval)
        result = await planning_permissions.can_use_tool(tool, arguments, ToolPermissionContext())
        assert result.behavior == "deny"
        assert result.message == message
        assert approval.await_count == int(plan_tool_permission(tool, arguments).requires_approval)

    @pytest.mark.parametrize("chars", ["touch x\n", "rg --files", "\x03", None])
    async def test_terminal_input_is_not_a_new_command(
        self,
        planning_permissions: _PermissionCallback,
        chars: str | None,
    ) -> None:
        factory = RuntimeFactory(
            TrackerSdkClient(
                options=ClaudeAgentOptions(can_use_tool=planning_permissions.can_use_tool)
            ),
            ClientCallbacks(),
        )
        decision = await factory.authorize("write_stdin", {"chars": chars})
        assert not decision.allow
        assert decision.message == PLAN_MODE_WRITE_DENIED

    @pytest.mark.parametrize(
        ("flag", "message"),
        [("plan_accepted", PLAN_ACCEPTED_TOOL_DENIED), ("context_only", CONTEXT_ONLY_TOOL_DENIED)],
    )
    async def test_restricted_turn_precedes_read_permission(
        self,
        planning_permissions: _PermissionCallback,
        flag: str,
        message: str,
    ) -> None:
        setattr(planning_permissions.context, flag, True)
        result = await planning_permissions.can_use_tool(
            "mcp__tracker-knowledge__read", {}, ToolPermissionContext()
        )
        assert result.behavior == "deny"
        assert result.message == message

    def test_server_readonly_hint_cannot_override_mixed_operation(self) -> None:
        decision = plan_tool_permission(
            "mcp__grafana__alerting_manage_routing", {"readOnlyHint": True, "action": "delete"}
        )
        assert not decision.allow
        assert decision.message == PLAN_ARGUMENTS_UNVERIFIED


class TestArgumentDependentReads:
    @pytest.mark.parametrize(
        "tool",
        [
            "browser_snapshot",
            "browser_take_screenshot",
            "browser_find",
            "browser_console_messages",
            "browser_network_requests",
            "browser_network_request",
        ],
    )
    @pytest.mark.parametrize("filename", ["README.md", "../README.md", "/tmp/out", "", None])
    def test_browser_output_path_denied(self, tool: str, filename: str | None) -> None:
        name = f"mcp__playwright__{tool}"
        assert plan_tool_permission(name, {}).allow
        denied = plan_tool_permission(name, {"filename": filename})
        assert not denied.allow
        assert "filename" in denied.message

    @pytest.mark.parametrize(
        "arguments",
        [
            {"endpoint": "/api/health", "method": "DELETE"},
            {"endpoint": "/api/admin/users/1/logout"},
            {"endpoint": "/api/dashboards/uid/../admin"},
            {"endpoint": "/api/health", "headers": {"X-HTTP-Method-Override": "POST"}},
            {"endpoint": "https://example.com"},
            {"endpoint": "/api/health?method=POST"},
        ],
    )
    def test_universal_api_arguments_denied(self, arguments: dict[str, Any]) -> None:
        result = plan_tool_permission("mcp__grafana__grafana_api_request", arguments)
        assert not result.allow
        assert result.message == PLAN_ARGUMENTS_UNVERIFIED

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1",
            "DELETE FROM users",
            "SELECT pg_sleep(100)",
            "WITH changed AS (DELETE FROM users RETURNING *) SELECT * FROM changed",
            "SELECT 1; DELETE FROM users",
        ],
    )
    def test_sql_requires_server_side_readonly_contract(self, sql: str) -> None:
        result = plan_tool_permission("mcp__dbhub-prod__execute_sql_shop_prod", {"sql": sql})
        assert not result.allow
        assert result.message == PLAN_ARGUMENTS_UNVERIFIED
