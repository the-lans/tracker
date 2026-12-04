"""Совместимость HTTP-стека и воспроизводимость Python-зависимостей."""

import tomllib
from importlib.metadata import version
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def locked_requirements() -> list[Requirement]:
    return [
        Requirement(line.strip())
        for line in (_BACKEND_DIR / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


class TestDependencyVersions:
    def test_http_telemetry_contract(self) -> None:
        app = FastAPI()

        @app.get("/")
        async def index() -> dict[str, str]:
            return {"status": "ok"}

        with TestClient(app) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_installed_versions_match_lock(self) -> None:
        for requirement in locked_requirements():
            if requirement.marker is not None and not requirement.marker.evaluate():
                continue
            installed = version(requirement.name)
            assert requirement.specifier.contains(installed, prereleases=True), (
                f"{requirement.name}: установлено {installed}, ожидается {requirement.specifier}"
            )

    def test_direct_requirements_match_lock(self) -> None:
        metadata = tomllib.loads((_BACKEND_DIR / "pyproject.toml").read_text())
        requirements = [
            *metadata["project"]["dependencies"],
            *metadata["project"]["optional-dependencies"]["dev"],
        ]
        locked = {
            canonicalize_name(requirement.name): requirement
            for requirement in locked_requirements()
            if requirement.marker is None or requirement.marker.evaluate()
        }
        for text in requirements:
            requirement = Requirement(text)
            pin = locked[canonicalize_name(requirement.name)]
            exact = [item.version for item in pin.specifier if item.operator == "=="]
            assert len(exact) == 1, f"Нет точной версии для {requirement.name}"
            assert requirement.specifier.contains(exact[0], prereleases=True), (
                f"{requirement.name}: pyproject.toml и requirements.txt расходятся"
            )
