"""
Выбор сервисов и передача локальных FROM-образов ограниченному BuildKit.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from db.models.test_runs import TestRun
from services import test_runs
from services.errors import ValidationError
from services.test_build_context import expand_build_args, prepare_local_base_images
from services.test_profile_types import TestProfile as Profile
from services.test_resources import MIB, limit_test_services
from services.test_resources import TestResourceBudget as Budget
from services.test_runs import select_test_services


class TestBuildContext:
    def test_dependency_budget(
        self,
    ) -> None:
        services: dict[str, Any] = {
            "app": {"depends_on": {"db": {"condition": "service_healthy"}}},
            "db": {"depends_on": ["cache"]},
            "cache": {},
            **{f"unused-{n}": {"build": {"context": "/outside"}} for n in range(20)},
        }
        config = select_test_services({"services": services}, "app")
        assert list(config["services"]) == ["app", "db", "cache"]
        limit_test_services(config["services"], Budget(1024 * MIB, 1, 128))
        assert config["services"]["app"]["mem_limit"] == 1024 * MIB // 3
        assert "mem_limit" not in services["unused-0"]

    def test_optional_dependency(
        self,
    ) -> None:
        assert list(
            select_test_services(
                {"services": {"app": {"depends_on": {"absent": {"required": False}}}}}, "app"
            )["services"]
        ) == ["app"]

    @pytest.mark.parametrize("selected", ["app", "absent"])
    def test_missing_service(self, selected: str) -> None:
        with pytest.raises(ValidationError):
            select_test_services({"services": {"app": {"depends_on": {"missing": {}}}}}, selected)

    @pytest.mark.parametrize(
        ("value", "args", "expected"),
        [
            ("$BASE", {"BASE": "local:tag"}, "local:tag"),
            ("${BASE:-alpine}", {"BASE": "$BASE/x"}, "$BASE/x"),
            ("${BASE:-${OTHER}}", {"BASE": "local:tag", "OTHER": "other"}, "local:tag"),
            ("${BASE}", {"BASE": "local:tag"}, "local:tag"),
            ("${BASE:-local:tag}", {}, "local:tag"),
            ("${BASE:-local:tag}", {"BASE": ""}, "local:tag"),
            ("${BASE:+other:tag}", {"BASE": "local:tag"}, "other:tag"),
            ("${BASE:-${OTHER}}", {"OTHER": "local:tag"}, "local:tag"),
        ],
    )
    def test_argument_substitution(self, value: str, args: dict[str, str], expected: str) -> None:
        assert expand_build_args(value, args) == expected

    def test_argument_cycle(
        self,
    ) -> None:
        assert expand_build_args("$BASE", {"BASE": "$OTHER", "OTHER": "$BASE"}) in {
            "$BASE",
            "$OTHER",
        }

    @pytest.mark.parametrize(
        ("value", "args"),
        [
            ("${A:-" * 34 + "base" + "}" * 34, {}),
            ("$BASE", {"BASE": "a" * 65537}),
            ("$BASE", {"BASE": "bad\x00value"}),
        ],
    )
    def test_argument_limits(self, value: str, args: dict[str, str]) -> None:
        with pytest.raises(ValidationError):
            expand_build_args(value, args)

    @pytest.mark.parametrize("base", ["local:tag", "${BASE}", "${BASE:-local:tag}"])
    async def test_local_oci_context(self, tmp_path: Path, base: str) -> None:
        calls: list[tuple[str, ...]] = []
        image_id = "sha256:" + "a" * 64
        config: dict[str, Any] = {
            "services": {
                "app": {"build": {"context": str(tmp_path), "args": {"BASE": "local:tag"}}}
            }
        }

        async def docker(*args: str) -> str:
            calls.append(args)
            if "--call=targets,format=json" in args:
                return json.dumps(
                    {
                        "targets": [
                            {"name": "first", "base": base},
                            {"name": "final", "base": "first"},
                        ]
                    }
                )
            if "--call=outline,format=json" in args:
                return json.dumps({"args": [{"name": "BASE", "value": "local:tag"}]})
            assert args == ("image", "inspect", "local:tag")
            return json.dumps([{"Id": image_id, "Os": "linux", "Architecture": "amd64"}])

        copied = []

        async def copy(args: list[str]) -> str:
            copied.append(args)
            layout = Path(args[-1].removeprefix("oci:"))
            layout.mkdir()
            (layout / "index.json").write_text(
                json.dumps({"manifests": [{"digest": "sha256:example"}]})
            )
            return ""

        await prepare_local_base_images(config, tmp_path, docker, copy)
        contexts = config["services"]["app"]["build"]["additional_contexts"]
        assert contexts == {
            "local:tag": f"oci-layout://{tmp_path}/local-images/{'a' * 64}@sha256:example"
        }
        assert len(copied) == 1 and f"docker-daemon:{image_id}" in copied[0]
        assert not any("first" in args for args in calls if args[:2] == ("image", "inspect"))

    async def test_undeclared_argument(self, tmp_path: Path) -> None:
        docker = AsyncMock(
            side_effect=[
                json.dumps({"targets": [{"base": "${BASE:-alpine:latest}"}]}),
                "{}",
                RuntimeError("No such image"),
            ]
        )
        config: dict[str, Any] = {
            "services": {
                "app": {
                    "build": {
                        "context": str(tmp_path),
                        "args": {"BASE": "$BASE/x"},
                    }
                }
            }
        }
        await prepare_local_base_images(config, tmp_path, docker, AsyncMock())
        assert docker.await_args is not None
        assert docker.await_args.args == ("image", "inspect", "alpine:latest")

    @pytest.mark.parametrize("base", ["local:tag", "local@sha256:" + "c" * 64])
    @pytest.mark.parametrize("stage_platform", ["$BUILDPLATFORM", "linux/arm64"])
    async def test_native_stage(self, tmp_path: Path, base: str, stage_platform: str) -> None:
        image_id = "sha256:" + "d" * 64
        docker = AsyncMock(
            side_effect=[
                json.dumps({"targets": [{"base": base, "platform": stage_platform}]}),
                "{}",
                *(
                    [json.dumps({"Os": "linux", "Arch": "arm64"})]
                    if stage_platform.startswith("$")
                    else []
                ),
                json.dumps([{"Id": image_id, "Os": "linux", "Architecture": "arm64"}]),
            ]
        )
        config: dict[str, Any] = {
            "services": {
                "app": {
                    "platform": "linux/amd64",
                    "build": {
                        "context": str(tmp_path),
                    },
                }
            }
        }

        async def copy(args: list[str]) -> str:
            assert f"docker-daemon:{image_id}" in args
            layout = Path(args[-1].removeprefix("oci:"))
            layout.mkdir()
            (layout / "index.json").write_text(
                json.dumps(
                    {
                        "manifests": [{"digest": "sha256:example"}],
                    }
                )
            )
            return ""

        await prepare_local_base_images(config, tmp_path, docker, copy)
        assert base in config["services"]["app"]["build"]["additional_contexts"]

    async def test_explicit_pull(self, tmp_path: Path) -> None:
        docker, copy = AsyncMock(), AsyncMock()
        await prepare_local_base_images(
            {"services": {"app": {"build": {"context": str(tmp_path), "pull": True}}}},
            tmp_path,
            docker,
            copy,
        )
        docker.assert_not_awaited()
        copy.assert_not_awaited()

    @pytest.mark.parametrize("missing", [True, False])
    async def test_image_lookup(self, tmp_path: Path, missing: bool) -> None:
        async def docker(*args: str) -> str:
            if "--call=targets,format=json" in args:
                return json.dumps({"targets": [{"base": "remote:tag"}]})
            if "--call=outline,format=json" in args:
                return "{}"
            raise RuntimeError("No such image" if missing else "Docker unavailable")

        copy = AsyncMock()
        config: dict[str, Any] = {"services": {"app": {"build": {"context": str(tmp_path)}}}}
        if missing:
            await prepare_local_base_images(config, tmp_path, docker, copy)
        else:
            with pytest.raises(RuntimeError, match="Docker unavailable"):
                await prepare_local_base_images(config, tmp_path, docker, copy)
        copy.assert_not_awaited()

    async def test_runtime_manifest(
        self,
        repos_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        directory = repos_root / "task" / ".tracker-test-runs" / str(uuid.uuid4())
        directory.mkdir(parents=True)
        repo = repos_root / "task" / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "compose.yml").write_text("services: {}")
        run = TestRun(
            id=uuid.uuid4(),
            repository_name="repo",
            logs="",
            profile=Profile(commands={"unit": "true"}).model_dump(),
        )
        executor = test_runs.ComposeExecutor(run, directory)
        commands: list[list[str]] = []

        async def command(args: list[str], *, capture: bool = False) -> str:
            commands.append(args)
            return (
                json.dumps(
                    {
                        "services": {
                            "app": {
                                "build": {"context": str(directory / "source")},
                                "depends_on": {"db": {}},
                            },
                            "db": {"image": "redis:7-alpine"},
                            "unused": {"build": {"context": "/outside-snapshot"}},
                        }
                    }
                )
                if capture
                else ""
            )

        async def build(_executor: Any) -> None:
            config = json.loads((directory / "compose.json").read_text())
            assert set(config["services"]) == {"app", "db"}
            assert "build" in config["services"]["app"]

        monkeypatch.setattr(executor, "command", command)
        monkeypatch.setattr(test_runs, "resolve_root_mount", AsyncMock(return_value=None))
        monkeypatch.setattr(test_runs, "prepare_local_base_images", AsyncMock())
        monkeypatch.setattr(test_runs, "build_test_images", build)
        await test_runs.prepare(executor)
        runtime = json.loads((directory / "compose.json").read_text())
        assert "build" not in runtime["services"]["app"]
        assert runtime["services"]["app"]["pull_policy"] == "never"
        assert runtime["services"]["app"]["image"].startswith(test_runs.project_name(run.id))
        assert commands[-1][-1] == "db" and "--no-build" in commands[-1]

    async def test_shared_image_and_alias(
        self,
        tmp_path: Path,
    ) -> None:
        config: dict[str, Any] = {
            "services": {name: {"build": {"context": str(tmp_path)}} for name in ("app", "worker")}
        }
        copied: list[list[str]] = []

        async def docker(*args: str) -> str:
            if "--call=targets,format=json" in args:
                return json.dumps(
                    {
                        "targets": [
                            {"name": "amd64-base", "base": "${TARGETARCH}-base"},
                            {"name": "final", "base": "amd64-base"},
                        ]
                    }
                )
            if "--call=outline,format=json" in args:
                return json.dumps({"args": [{"name": "TARGETARCH"}]})
            if args[0] == "version":
                return json.dumps({"Os": "linux", "Arch": "amd64"})
            assert args == ("image", "inspect", "amd64-base")
            return json.dumps(
                [{"Id": "sha256:" + "b" * 64, "Os": "linux", "Architecture": "amd64"}]
            )

        async def copy(args: list[str]) -> str:
            copied.append(args)
            layout = Path(args[-1].removeprefix("oci:"))
            layout.mkdir()
            (layout / "index.json").write_text(
                json.dumps({"manifests": [{"digest": "sha256:example"}]})
            )
            return ""

        await prepare_local_base_images(config, tmp_path, docker, copy)
        assert len(copied) == 1
        assert "docker-daemon:sha256:" + "b" * 64 in copied[0]
        for service in config["services"].values():
            assert "amd64-base" in service["build"]["additional_contexts"]

    async def test_explicit_context(self, tmp_path: Path) -> None:
        docker = AsyncMock(
            side_effect=[
                json.dumps({"targets": [{"base": "base"}]}),
                "{}",
            ]
        )
        copy = AsyncMock()
        contexts = {"base": str(tmp_path / "explicit")}
        config: dict[str, Any] = {
            "services": {
                "app": {
                    "build": {
                        "context": str(tmp_path),
                        "additional_contexts": contexts,
                    }
                }
            }
        }
        await prepare_local_base_images(config, tmp_path, docker, copy)
        assert docker.await_count == 2
        copy.assert_not_awaited()
        assert contexts == {"base": str(tmp_path / "explicit")}
