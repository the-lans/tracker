"""Работоспособность HTTP и совместимость используемых вызовов SDK."""

import inspect
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeSDKClient
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai_codex.client import CodexClient
from packaging.requirements import Requirement


class TestHttpStack:
    def test_http_telemetry_contract(self) -> None:
        app = FastAPI()

        @app.get("/")
        async def index() -> dict[str, str]:
            return {"status": "ok"}

        with TestClient(app) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


class TestSdkContracts:
    @pytest.mark.parametrize(
        ("client", "method", "arguments"),
        [
            (ClaudeSDKClient, "connect", ()),
            (ClaudeSDKClient, "query", ("prompt",)),
            (ClaudeSDKClient, "receive_response", ()),
            (ClaudeSDKClient, "interrupt", ()),
            (ClaudeSDKClient, "disconnect", ()),
            (CodexClient, "start", ()),
            (CodexClient, "initialize", ()),
            (CodexClient, "close", ()),
        ],
    )
    def test_used_calls_remain_supported(
        self, client: type[Any], method: str, arguments: tuple[object, ...]
    ) -> None:
        # Проверяем используемый вызов, а не полный список методов/параметров SDK.
        # Новые методы и необязательные аргументы не нарушают этот контракт.
        inspect.signature(getattr(client, method)).bind(object(), *arguments)

    @pytest.mark.parametrize(
        ("package", "argument"),
        [
            ("claude-agent-sdk", "CLAUDE_AGENT_SDK_VERSION"),
            ("openai-codex", "CODEX_SDK_VERSION"),
        ],
    )
    def test_worker_and_session_use_the_same_sdk(self, package: str, argument: str) -> None:
        root = Path(__file__).resolve().parents[2]
        dependencies = tomllib.loads((root / "backend/pyproject.toml").read_text())["project"][
            "dependencies"
        ]
        requirement = next(
            Requirement(item) for item in dependencies if Requirement(item).name == package
        )
        dockerfile = (root / "runners/tracker-session/Dockerfile").read_text()
        configured = re.search(rf"^ARG {argument}=(\S+)$", dockerfile, re.MULTILINE)
        assert configured is not None
        assert configured.group(1) in requirement.specifier
