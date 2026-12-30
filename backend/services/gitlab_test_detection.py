"""
Определение только известного test-only контракта, без запуска CI и записи настроек.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from services.gitlab_test_contract import GitlabChecks
from services.task_artifacts import resolve_inside

MAX_CI_FILE_BYTES = 64 * 1024
SUPPORTED_VERSIONS = {"v1.7.0": "test-only-v1.7.0"}
NORMAL_RULE = (
    '($TEST_ONLY == null || $TEST_ONLY == "" || $TEST_ONLY == "0") '
    '&& ($TEST_PROFILE == null || $TEST_PROFILE == "")'
)
SCRIPT_FILES = {
    "unit": "unittests.sh",
    "lint": "lint.sh",
    "integration": "integrationtests.sh",
}
JOB_NAMES = {"unit": "test:unit", "lint": "lint", "integration": "test:integration"}


@dataclass(frozen=True, slots=True)
class DetectedGitlabContract:
    configuration_version: str
    checks: GitlabChecks


def script_exists(root: Path, filename: str) -> bool:
    return resolve_inside(root, "scripts/" + filename).is_file()


def _documents(root: Path, filename: str) -> list[Any] | None:
    path = resolve_inside(root, filename)
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        content = stream.read(MAX_CI_FILE_BYTES + 1)
    return parse_documents(content)


def parse_documents(content: bytes) -> list[Any] | None:
    if len(content) > MAX_CI_FILE_BYTES:
        return None
    try:
        if any(
            isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
            for token in yaml.scan(content)
        ):
            return None
        return [document for document in yaml.safe_load_all(content) if document is not None]
    except (yaml.YAMLError, UnicodeError, RecursionError):
        return None


def _root_routes_test_only(documents: list[Any] | None) -> bool:
    if not documents or len(documents) > 2:
        return False
    if len(documents) == 2 and (
        not isinstance(documents[0], dict) or set(documents[0]) != {"spec"}
    ):
        return False
    document = documents[-1]
    if not isinstance(document, dict) or set(document) != {"include"}:
        return False
    includes = document["include"]
    if not isinstance(includes, list) or len(includes) != 2:
        return False
    routes: dict[str, Any] = {}
    for item in includes:
        if not isinstance(item, dict) or not isinstance(item.get("local"), str):
            return False
        if set(item) - {"local", "inputs", "rules"}:
            return False
        path = item["local"].lstrip("/")
        if path in routes:
            return False
        routes[path] = item.get("rules")
    return routes == {
        ".gitlab/ci/normal.yml": [{"if": NORMAL_RULE}],
        ".gitlab/ci/test-only.yml": [{"if": NORMAL_RULE, "when": "never"}, {"when": "always"}],
    }


def detect_test_only_contract(root: Path) -> DetectedGitlabContract | None:
    return contract_from_documents(
        _documents(root, ".gitlab-ci.yml"),
        _documents(root, ".gitlab/ci/test-only.yml"),
        {check: script_exists(root, filename) for check, filename in SCRIPT_FILES.items()},
    )


def contract_from_documents(
    router: list[Any] | None, documents: list[Any] | None, scripts: dict[str, bool]
) -> DetectedGitlabContract | None:
    template_project = os.environ.get("TRACKER_GITLAB_TEMPLATE_PROJECT", "").strip()
    if not template_project:
        return None
    if not _root_routes_test_only(router):
        return None
    if not documents or len(documents) != 1 or not isinstance(documents[0], dict):
        return None
    document = documents[0]
    if set(document) - {"include", "build:test", *JOB_NAMES.values()}:
        return None
    includes = document.get("include")
    if not isinstance(includes, list) or len(includes) != 1:
        return None
    template = includes[0]
    if not isinstance(template, dict) or set(template) != {"project", "ref", "file"}:
        return None
    if template["project"] != template_project or template["file"] != "/test-only.yml":
        return None
    ref = template["ref"]
    if not isinstance(ref, str) or ref not in SUPPORTED_VERSIONS:
        return None
    preparation = document.get("build:test", {})
    if not isinstance(preparation, dict) or (
        preparation.get("when") == "never" or preparation.get("rules") == [{"when": "never"}]
    ):
        return None
    groups: dict[str, list[str]] = {}
    for check in SCRIPT_FILES:
        name = JOB_NAMES[check]
        job = document.get(name, {})
        if not isinstance(job, dict):
            return None
        enabled = (
            scripts.get(check, False)
            and job.get("when") != "never"
            and job.get("rules") != [{"when": "never"}]
        )
        groups[check] = [name] if enabled else []
    if not any(groups.values()):
        return None
    return DetectedGitlabContract(
        configuration_version=SUPPORTED_VERSIONS[ref],
        checks=GitlabChecks(preparation=["build:test"], **groups),
    )
