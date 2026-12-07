"""
Определения инструментов Tracker и адаптер к in-process MCP Claude.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from claude_agent_sdk import SdkMcpTool
from claude_agent_sdk import create_sdk_mcp_server as create_claude_mcp_server
from claude_agent_sdk.types import McpSdkServerConfig

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
_SERVERS: WeakKeyDictionary[Any, tuple[HostTool, ...]] = WeakKeyDictionary()
_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array"}


@dataclass(frozen=True)
class HostTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler
    annotations: Any = None

    def schema(self) -> dict[str, Any]:
        if "type" in self.input_schema or "properties" in self.input_schema:
            return self.input_schema
        return {
            "type": "object",
            "properties": {
                key: {"type": _JSON_TYPES[value]} for key, value in self.input_schema.items()
            },
            "required": list(self.input_schema),
            "additionalProperties": False,
        }


def tool(
    name: str, description: str, input_schema: dict[str, Any]
) -> Callable[[Handler], HostTool]:
    def decorate(handler: Handler) -> HostTool:
        return HostTool(name, description, input_schema, handler)

    return decorate


def create_sdk_mcp_server(
    name: str, version: str = "1.0.0", tools: list[HostTool] | None = None
) -> McpSdkServerConfig:
    definitions = tuple(tools or ())
    config = create_claude_mcp_server(
        name=name,
        version=version,
        tools=[SdkMcpTool(t.name, t.description, t.schema(), t.handler) for t in definitions],
    )
    _SERVERS[config["instance"]] = definitions
    return config


def definitions(config: Mapping[str, Any]) -> tuple[HostTool, ...]:
    instance = config.get("instance")
    if instance is None or instance not in _SERVERS:
        raise ValueError("Неизвестный сервер инструментов Tracker")
    return _SERVERS[instance]
