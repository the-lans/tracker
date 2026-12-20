"""Чтение shell при планировании не должно разрешать изменения."""

import asyncio
import shlex
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext

from services.plan_mode import _PermissionCallback
from services.plan_shell import MAX_SHELL_COMMAND_LENGTH, is_plan_shell_read
from services.plan_tools import plan_tool_permission
from tests.git_support import commit_file, run


class TestPlanShell:
    @pytest.mark.parametrize(
        "command",
        [
            "test -e docs/ingest-smoke.md",
            "cat README.md; command -v go; test -f go.mod",
            "command -v go || true",
            'for tool in go gcc ast-index; do command -v "$tool" || true; done',
            'cat README.md; for tool in go gcc; do command -v "$tool" || true; done',
        ],
    )
    def test_static_research(self, command: str) -> None:
        assert is_plan_shell_read(command)

    @pytest.mark.parametrize(
        "command",
        [
            'for tool in go; do "$tool"; done',
            'for tool in $(unknown); do command -v "$tool" || true; done',
            'for tool in go; do command -v "$other" || true; done',
            'for tool in go; do command -v "$tool" || true; done; touch changed',
            'touch changed; for tool in go; do command -v "$tool" || true; done',
            'for tool in go; do command -v "$tool" || touch changed; done',
            'test -e "$(unknown)"',
            "for tool in " + " ".join(["go"] * 65) + '; do command -v "$tool" || true; done',
        ],
    )
    def test_unverified_research(self, command: str) -> None:
        assert not is_plan_shell_read(command)

    @pytest.mark.parametrize("separator", ["; ", " && ", "\n"])
    def test_git_read_suggestion(self, separator: str) -> None:
        original = separator.join(["git status --short", "cat README.md", "git diff --stat"])
        decision = plan_tool_permission("Bash", {"command": original})
        assert not decision.allow
        assert not decision.requires_approval
        suggested = decision.message.split("\n", 1)[1]
        assert is_plan_shell_read(suggested)
        assert suggested.count("git --no-pager --no-optional-locks -c core.fsmonitor=false") == 2
        assert "diff --no-ext-diff --no-textconv --stat" in suggested
        assert suggested.count(separator) == 2

    @pytest.mark.parametrize(
        "command",
        [
            (
                "rg -n 'Проверка производительности' README.md; "
                "sed -n '1,100p' master-api/app/api/errors/exception_handlers.py; "
                "rg --files master-api/app/api/errors"
            ),
            "sed -n '1,85p' README.md && rg --files master-api",
            (
                "pwd; ls -la; cat README.md; head -n 25 README.md; "
                "tail -n 10 README.md; wc -l README.md"
            ),
            "find ./master-api -name README.md -type f -print",
            "git --no-pager --no-optional-locks -c core.fsmonitor=false status --short",
            (
                "git --no-pager --no-optional-locks -c core.fsmonitor=false "
                "diff --no-ext-diff --no-textconv"
            ),
            "rg -n 'replica|worker|timeout' master-api/.infra/helm/values*",
            "nl -ba README.md | sed -n '20,80p'",
            "cd master-api && cat README.md",
            "pwd\ncat README.md\n",
            "sed -n '20,40p;60,80p' README.md",
            "sed -n '80,$p' README.md",
            "rg --glob='*.py' --max-count=5 'async def' . | head -n 40",
            "grep -n timeout README.md | cut -d : -f 1 | sort -n",
            "command -v python docker",
            "rg 'foo$|bar\\d{2}' README.md",
        ],
    )
    def test_read_commands(self, command: str) -> None:
        assert is_plan_shell_read(command)

    @pytest.mark.parametrize(
        "command",
        [
            None,
            "",
            "rg x .; rm file",
            "sed -i s/a/b/ README.md",
            "sed -n '1e touch x' README.md",
            "rg --pre touch x",
            "rg x *",
            "rg x {--pre=touch,README.md}",
            "rg x [/-]*",
            "rg x prefix*/--pre=touch",
            "find . -delete",
            "git status --short",
            (
                "git --no-pager --no-optional-locks -c core.fsmonitor=false "
                "diff --no-ext-diff --no-textconv --output=changed"
            ),
            "git --no-pager --no-optional-locks -c core.fsmonitor=false diff --ext-diff",
            "git --no-pager --no-optional-locks -c core.fsmonitor=false reset --hard",
            "find . -exec touch changed ;",
            "find . -fprint changed",
            "tail -f README.md",
            "sed -n '1p' -f commands README.md",
            "rg x" * 10000,
            ";".join(["rg x"] * 65),
            "rg --pre=touch x",
            "rg x > out",
            "rg $(touch x)",
            "rg `touch x`",
            "rg x | sh",
            "rg x || touch x",
            "rg x &",
            "rg x;",
            "sed -n '1p' --file=commands",
            "rg x\nrm x",
            "rg 'unterminated",
        ],
    )
    def test_unsafe_commands(self, command: object) -> None:
        assert not is_plan_shell_read(command)

    @pytest.mark.parametrize(
        ("command", "behavior"),
        [
            ("rg --files .; sed -n '1,100p' README.md", "allow"),
            ("rg --files .; touch changed", "deny"),
        ],
    )
    async def test_callback(
        self,
        planning_permissions: _PermissionCallback,
        command: str,
        behavior: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            _PermissionCallback,
            "_approve_action",
            AsyncMock(return_value=PermissionResultDeny(message="Не разрешено пользователем")),
        )
        result = await planning_permissions.can_use_tool(
            "Bash", {"command": command}, ToolPermissionContext()
        )
        assert result.behavior == behavior

    @pytest.mark.skipif(shutil.which("rg") is None, reason="Для проверки CLI требуется ripgrep")
    async def test_read_preserves_files(
        self, tmp_path: Path, planning_permissions: _PermissionCallback
    ) -> None:
        files = {
            "README.md": "Проверка производительности при реализации и ревью\n",
            "master-api/app/api/errors/exception_handlers.py": "def handle(): pass\n",
            "master-api/app/api/schema/response.py": "class Response: pass\n",
            "master-api/app/core/metrics.py": "counter = 1\n",
            "master-api/.infra/helm/values-test.yaml": "replicas: 2\n",
            "master-api/run.sh": "worker timeout\n",
            "master-api/app/external/clients/redis_client.py": "max_connections = 10\n",
        }
        for name, content in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        command = "; ".join(
            [
                "rg -n 'Проверка производительности при реализации и ревью' README.md",
                "sed -n '1,100p' master-api/app/api/errors/exception_handlers.py",
                "rg --files master-api/app/api/errors",
                "sed -n '1,100p' master-api/app/api/schema/response.py",
                "sed -n '1,85p' master-api/app/core/metrics.py",
                "rg -n 'def .*' .",
                "rg --glob '*.py' counter .",
                "find . -name '*.py' -type f -print",
                "rg -n 'replica|worker|timeout|max_connections' master-api/.infra/helm/values* "
                "master-api/run.sh master-api/app/external/clients/redis_client.py",
            ]
        )
        decision = await planning_permissions.can_use_tool(
            "Bash", {"command": command}, ToolPermissionContext()
        )
        assert decision.behavior == "allow"
        process = await asyncio.create_subprocess_shell(
            command, cwd=tmp_path, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            async with asyncio.timeout(10):
                stdout, stderr = await process.communicate()
            assert process.returncode == 0, stderr.decode()
            assert "Проверка производительности" in stdout.decode()
            assert "max_connections = 10" in stdout.decode()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert {
            str(path.relative_to(tmp_path)): path.read_text()
            for path in tmp_path.rglob("*")
            if path.is_file()
        } == files

    @pytest.mark.parametrize(
        ("command", "allowed"),
        [
            pytest.param("rg " + "a" * (MAX_SHELL_COMMAND_LENGTH - 3), True, id="ascii-boundary"),
            pytest.param(
                "rg " + "a" * (MAX_SHELL_COMMAND_LENGTH - 2), False, id="ascii-over-limit"
            ),
            pytest.param("rg " + "я" * 8190, True, id="utf8-below-limit"),
            pytest.param("rg " + "я" * 8191, False, id="utf8-over-limit"),
            pytest.param("rg " + chr(0xD800), False, id="invalid-unicode"),
        ],
    )
    def test_utf8_limit(self, command: str, allowed: bool) -> None:
        assert is_plan_shell_read(command) is allowed


class TestQuotedReadPatterns:
    @pytest.mark.parametrize(
        "command",
        [
            "rg -n 'def .*' .",
            "rg --glob '*.py' example .",
            "find . -name '*.py' -type f -print",
            'rg -n "class [A-Z].*" .',
            "rg ';' README.md",
            "rg '&&' README.md",
            "rg -n '#' README.md",
            "cat ./file#name",
            "rg 'def .*' .; sed -n '1,10p' README.md",
        ],
    )
    async def test_allowed_by_callback(
        self, planning_permissions: _PermissionCallback, command: str
    ) -> None:
        result = await planning_permissions.can_use_tool(
            "Bash", {"command": command}, ToolPermissionContext()
        )
        assert result.behavior == "allow"

    @pytest.mark.parametrize(
        "command",
        [
            "rg --glob *.py example .",
            "find . -name *.py -print",
            "rg 'safe' *",
            "rg x . # comment",
            "rg x . &&& cat README.md",
        ],
    )
    def test_unsafe_expansions(self, command: str) -> None:
        assert not is_plan_shell_read(command)


@pytest.fixture(params=["external", "textconv"])
def git_diff_reader(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, Path]:
    """Настоящие diff/textconv, которые при запуске создают контрольный файл."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run("git", "init", "-q", cwd=repo)
    commit_file(repo, "README.md", "before\n", message="initial")
    marker = tmp_path / "helper-called"
    helper = tmp_path / "diff-helper"
    helper.write_text("#!/bin/sh\ntouch " + shlex.quote(str(marker)) + '\ncat "$1"\n')
    helper.chmod(0o700)
    if request.param == "external":
        run("git", "config", "diff.external", shlex.quote(str(helper)), cwd=repo)
    else:
        (repo / ".gitattributes").write_text("README.md diff=review\n")
        run("git", "config", "diff.review.textconv", shlex.quote(str(helper)), cwd=repo)
    (repo / "README.md").write_text("after\n")
    run("git", "diff", "--", "README.md", cwd=repo)
    assert marker.exists(), "Контрольный вызов должен действительно запускать helper"
    marker.unlink()
    return repo, marker


class TestGitReadOptions:
    @pytest.mark.parametrize(
        ("arguments", "allowed"),
        [
            ("--no-ext-diff --no-textconv -- README.md", True),
            ("-- README.md --no-ext-diff --no-textconv", False),
            ("--no-ext-diff -- README.md --no-textconv", False),
            ("--no-textconv -- README.md --no-ext-diff", False),
            ("README.md # --no-ext-diff --no-textconv", False),
            ("--no-ext-diff --no-textconv -- README.md --no-ext-diff", True),
        ],
    )
    async def test_option_positions(
        self,
        git_diff_reader: tuple[Path, Path],
        planning_permissions: _PermissionCallback,
        arguments: str,
        allowed: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            _PermissionCallback,
            "_approve_action",
            AsyncMock(return_value=PermissionResultDeny(message="Не разрешено пользователем")),
        )
        repo, marker = git_diff_reader
        command = "git --no-pager --no-optional-locks -c core.fsmonitor=false diff " + arguments
        result = await planning_permissions.can_use_tool(
            "Bash", {"command": command}, ToolPermissionContext()
        )
        assert (result.behavior == "allow") is allowed
        if allowed:
            run("sh", "-c", command, cwd=repo)
        assert not marker.exists()
