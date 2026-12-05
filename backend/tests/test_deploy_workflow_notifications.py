"""
Выполняем реальный shell-шаг workflow с SSH-заглушкой вместо сервера.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


class TestWorkflow:
    def test_capability_connection_failure_stops_deploy(self, tmp_path: Path) -> None:
        ssh = tmp_path / "ssh"
        ssh.write_text('#!/bin/sh\necho "$2" >> "$RUNNER_TEMP/ssh-calls"\nexit 255\n')
        ssh.chmod(0o755)
        workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
        script = next(
            step["run"]
            for step in workflow["jobs"]["deploy"]["steps"]
            if step.get("name") == "Deploy"
        )
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            env={
                **os.environ,
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "FORCE": "true",
                "RUNNER_TEMP": str(tmp_path),
            },
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 255, result.stdout + result.stderr
        assert (tmp_path / "ssh-calls").read_text().splitlines() == ["capabilities"]

    @pytest.mark.parametrize(
        "managed,code,drop",
        [
            (True, 0, "none"),
            (True, 1, "none"),
            (True, 3, "none"),
            (False, 0, "none"),
            (True, 0, "once"),
            (True, 255, "always"),
        ],
    )
    def test_context_and_result(self, tmp_path: Path, managed: bool, code: int, drop: str) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Тест",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Тест",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        message = "Релиз & <пример>\n\n{RUN_NUMBER}\nстрока с $() и `командой`"
        subprocess.run(
            ["git", "-C", str(repo), "commit", "--allow-empty", "-qm", message], env=env, check=True
        )
        sha = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
        ).strip()
        binary = tmp_path / "bin"
        binary.mkdir()
        ssh = binary / "ssh"
        ssh.write_text("""#!/bin/bash
    case "$2" in
     capabilities) [ "$TEST_MANAGED" = true ] || exit 2; echo deploy-notifications-v1 ;;
     deploy-notify*)
       cat > "$RUNNER_TEMP/context-received.json"
       if [ "$TEST_DROP" = always ]; then exit 255; fi
       if [ "$TEST_DROP" = once ] && [ ! -f "$RUNNER_TEMP/dropped" ]; then
         touch "$RUNNER_TEMP/dropped"; exit 255
       fi
       echo '[deploy-result] {"status":"Итог","stage":"Проверка","rollback":"Не выполнялся"}'
       echo "[deploy-managed]"
       exit "$TEST_CODE" ;;
     deploy*) exit "$TEST_CODE" ;;
     *) exit 99 ;;
    esac
    """)
        ssh.chmod(0o755)
        (binary / "sleep").write_text("#!/bin/sh\nexit 0\n")
        (binary / "sleep").chmod(0o755)
        env.update(
            {
                "PATH": str(binary) + os.pathsep + os.environ["PATH"],
                "SHA": sha,
                "FORCE": "false",
                "RUN_ID": "123",
                "RUN_NUMBER": "7",
                "RUN_ATTEMPT": "2",
                "REPOSITORY": "the-lans/tracker",
                "SERVER_URL": "https://github.com",
                "DEPLOY_DOMAIN": "example.com",
                "DEPLOY_WAIT_IDLE_MINUTES": "60",
                "RUNNER_TEMP": str(tmp_path),
                "GITHUB_OUTPUT": str(tmp_path / "outputs"),
                "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
                "TEST_MANAGED": str(managed).lower(),
                "TEST_CODE": str(code),
                "TEST_DROP": drop,
            }
        )
        workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
        steps = workflow["jobs"]["deploy"]["steps"]
        script = next(step["run"] for step in steps if step.get("name") == "Deploy")
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == (1 if code == 3 else code), result.stdout + result.stderr
        outputs = (tmp_path / "outputs").read_text()
        assert f"managed={str(managed and drop != 'always').lower()}" in outputs
        assert f"notification_mode={str(managed).lower()}" in outputs
        assert f"changed={str(code != 3).lower()}" in outputs
        if managed:
            context = json.loads((tmp_path / "context-received.json").read_text())
            assert context["COMMIT_SHA"] == sha
            assert context["COMMIT_MESSAGE"] == message
            assert context["RUN_URL"].endswith("/runs/123/attempts/2")
            if drop != "always":
                assert "Откат: Не выполнялся" in (tmp_path / "summary").read_text()
            else:
                assert "steps.deploy.outputs.notification_mode != 'true'" in next(
                    step["if"] for step in steps if step.get("id") == "rollback"
                )
        else:
            assert not (tmp_path / "context-received.json").exists()
