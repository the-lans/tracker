"""
Единственное место сопоставления конфигураций SDK и политики Tracker.
"""

from __future__ import annotations

import copy
import json
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import ClaudeAgentOptions, ToolPermissionContext

from clients.agent_client import AgentClient, ClientCallbacks
from clients.agent_permissions import ToolDecision
from clients.agent_types import AgentError, Runtime, SessionRef
from clients.claude_agent import TrackerSdkClient
from clients.claude_client import ClaudeClient
from clients.codex_agent import CodexRuntimeConfig
from clients.codex_client import CodexClient
from clients.codex_prompts import workspace_instructions
from clients.host_tools import HostTool, definitions
from prompts.agent import PLAN_ACCEPTED_MESSAGE

if TYPE_CHECKING:
    from clients.claude_agent import ClaudeAgentClientProtocol

_READ_PROGRAMS = frozenset({"pwd", "cat", "head", "tail", "wc", "ls"})
_RG_FLAGS = frozenset(
    {"-n", "-i", "-l", "-S", "-s", "-F", "--files", "--hidden", "--glob", "-g", "--"}
)
_SED_MIN_ARGS = 4
_PATCH_PATHS = re.compile(
    r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE
)
_SHELL_SYNTAX = re.compile(r"[;&|<>`$\n\r]")


def read_command(command: str) -> bool:
    """
    Только простое чтение: неизвестные команды не получают льготных прав.
    """
    if _SHELL_SYNTAX.search(command):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv or "/" in argv[0]:
        return False
    if argv[0] in _READ_PROGRAMS:
        return True
    if argv[0] == "rg":
        return all(not arg.startswith("-") or arg in _RG_FLAGS for arg in argv[1:])
    if argv[0] == "sed":
        return (
            len(argv) >= _SED_MIN_ARGS
            and argv[1] == "-n"
            and bool(re.fullmatch(r"\d+(?:,\d+)?p", argv[2]))
        )
    return False


def patch_command(command: str) -> str | None:
    match = re.fullmatch(
        r"apply_patch[ \t]+<<[ \t]*'([A-Za-z_][A-Za-z0-9_]*)'[ \t]*\n([\s\S]+)\n\1[ \t]*",
        command.strip(),
    )
    if match is None or match[1] in match[2].splitlines():
        return None
    return match[2]


class RuntimeFactory:
    def __init__(self, client: ClaudeAgentClientProtocol, callbacks: ClientCallbacks) -> None:
        self.original = client
        self.callbacks = callbacks
        self.options: ClaudeAgentOptions | None = getattr(client, "runtime_options", None)
        self.context_only = False
        self.initial_used = False

    @property
    def config_dir(self) -> Path | None:
        if self.options is None:
            return None
        value = self.options.env.get("CLAUDE_CONFIG_DIR")
        return Path(value) if value else None

    async def authorize(self, name: str, args: dict[str, Any]) -> ToolDecision:
        if self.context_only:
            return ToolDecision(False, "Служебный перенос контекста не выполняет инструменты")
        if self.options is None:
            return ToolDecision(False)
        original_name = name
        if name == "view_image":
            name = "Read"
            args = {**args, "file_path": args.get("path", "")}
        if self.options.can_use_tool is None:
            return ToolDecision(name in (self.options.allowed_tools or []))
        if name in {"exec_command", "shell_command", "shell"}:
            name = "Bash"
            args = {**args, "command": args.get("command", args.get("cmd", ""))}
        elif name == "write_stdin":
            name = "Bash"
            args = {**args, "command": args.get("chars", "")}
        elif name == "apply_patch":
            args = {
                **args,
                "command": args.get("command", args.get("input", args.get("patch", ""))),
            }
        if name == "Bash" and original_name != "write_stdin":
            command = str(args.get("command", ""))
            patch = patch_command(command)
            if patch is not None:
                name, args = "apply_patch", {"command": patch}
            elif re.match(r"apply_patch(?:\s|$)", command.lstrip()):
                return ToolDecision(False, "Для patch разрешён только один quoted heredoc")
        if (
            name == "Bash"
            and original_name != "write_stdin"
            and read_command(str(args.get("command", "")))
        ):
            name = "Read"
        if name in {"apply_patch", "Edit", "Write"} and "command" in args:
            paths = _PATCH_PATHS.findall(args["command"])
            if not paths:
                return ToolDecision(False, "Не определены пути изменения файлов")
            for path in paths:
                decision = await self.options.can_use_tool(
                    "Edit", {"file_path": path}, ToolPermissionContext()
                )
                if decision.behavior != "allow":
                    return ToolDecision(False, getattr(decision, "message", "Действие запрещено"))
            return ToolDecision(True)
        decision = await self.options.can_use_tool(name, args, ToolPermissionContext())
        updated = getattr(decision, "updated_input", None)
        # Для чтения меняется только проверяемое право, а не аргументы Bash.
        return ToolDecision(
            decision.behavior == "allow",
            getattr(decision, "message", "Разрешено политикой Tracker"),
            updated if name == original_name else None,
        )

    def create(self, runtime: Runtime, resume: SessionRef | None = None) -> AgentClient:
        if runtime == "claude":
            return self._create_claude(resume)
        if runtime == "codex":
            return self._create_codex(resume)
        raise AgentError("Неизвестный исполнитель сессии")

    def _create_claude(self, resume: SessionRef | None) -> ClaudeClient:
        expected = resume.native_id if resume else None
        if not self.initial_used and (self.options is None or self.options.resume == expected):
            self.initial_used = True
            return ClaudeClient(self.original, self.callbacks)
        if self.options is None:
            raise AgentError("Нет конфигурации для восстановления клиента Claude")
        options = copy.copy(self.options)
        options.resume = resume.native_id if resume else None
        options.fork_session = False
        original_callback = options.can_use_tool

        async def allowed(
            name: str, args: dict[str, Any], context: ToolPermissionContext
        ) -> PermissionResultAllow | PermissionResultDeny:
            if self.context_only or original_callback is None:
                return PermissionResultDeny(message="Служебный перенос контекста")
            return await original_callback(name, args, context)

        options.can_use_tool = allowed
        return ClaudeClient(TrackerSdkClient(options=options), self.callbacks)

    def _create_codex(self, resume: SessionRef | None) -> CodexClient:
        if self.options is None or self.config_dir is None:
            raise AgentError("Не настроен исполнитель Codex")
        self.initial_used = True
        servers: dict[str, Any] = {}
        tools: dict[str, HostTool] = {}
        configured_servers = self.options.mcp_servers
        if not isinstance(configured_servers, dict):
            raise AgentError("MCP-серверы Codex должны быть настроены явно")
        for name, config in configured_servers.items():
            if config.get("type") == "sdk":
                for tool in definitions(config):
                    tools[f"mcp__{name}__{tool.name}"] = tool
            elif config.get("type") == "http":
                servers[name] = config
            else:
                raise AgentError("Неподдерживаемый тип MCP-сервера Codex")

        tools.update(self._tracker_tools())
        system = self.options.system_prompt
        instructions = system.get("append", "") if isinstance(system, dict) else system or ""
        if not isinstance(instructions, str):
            raise AgentError("Системные инструкции должны быть строкой")
        instruction_root = Path(
            self.options.env.get("TRACKER_INSTRUCTIONS_ROOT", str(self.options.cwd))
        )
        instructions += workspace_instructions(instruction_root)
        instructions += (
            "\nFor plan mode submit the final plan through tracker_submit_plan. "
            "Do not implement it until the next turn. For questions use tracker_ask_questions. "
            "Use the Tracker Git tools for authenticated remote operations. "
            "If no apply_patch tool is listed, edit files using exec_command with a single "
            "quoted heredoc: apply_patch <<'PATCH'\n<patch>\nPATCH. "
            "Only Tracker may start new turns; do not schedule autonomous work."
        )
        if self.options.cwd is None:
            raise AgentError("Не настроен рабочий каталог Codex")
        return CodexClient(
            CodexRuntimeConfig(
                cwd=str(self.options.cwd),
                config_dir=self.config_dir,
                cli_path=str(self.options.cli_path) if self.options.cli_path is not None else None,
                env=self.options.env,
                authorize=self.authorize,
                resume=resume.native_id if resume else None,
                fork=bool(self.options.fork_session),
                max_turns=self.options.max_turns,
                instructions=instructions,
                instruction_root=instruction_root,
                mcp_servers=servers,
                host_tools=tools,
            ),
            self.callbacks,
        )

    def _tracker_tools(self) -> dict[str, HostTool]:
        tools: dict[str, HostTool] = {}

        async def submit_plan(args: dict[str, Any]) -> dict[str, Any]:
            decision = await self.authorize("ExitPlanMode", args)
            return {
                "is_error": not decision.allow and decision.message != PLAN_ACCEPTED_MESSAGE,
                "content": [{"type": "text", "text": decision.message}],
            }

        async def ask_question(args: dict[str, Any]) -> dict[str, Any]:
            decision = await self.authorize("AskUserQuestion", args)
            return {
                "is_error": not decision.allow,
                "content": [{"type": "text", "text": json.dumps(decision.updated_input or {})}],
            }

        tools["tracker_submit_plan"] = HostTool(
            "tracker_submit_plan",
            "Submit the plan for the user's decision; then stop this turn.",
            {"plan": str},
            submit_plan,
        )
        tools["tracker_ask_questions"] = HostTool(
            "tracker_ask_questions",
            "Ask the user questions through Tracker.",
            {
                "type": "object",
                "properties": {"questions": {"type": "array"}},
                "required": ["questions"],
                "additionalProperties": False,
            },
            ask_question,
        )
        return tools
