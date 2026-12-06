import json
import os
from pathlib import Path
from openai_codex.client import CodexClient, CodexConfig
from openai_codex.generated.v2_all import CommandExecResponse

ROOT = Path("/research")
os.environ["CODEX_HOME"] = os.environ.get(
    "RESEARCH_CODEX_HOME", str(ROOT / "codex-home")
)
os.environ["RESEARCH_TOKEN"] = (ROOT / "session-token").read_text()
script = """from pathlib import Path
inside=Path('/research/workspace/sandbox-inside.txt')
outside=Path('OUTSIDE_PATH_PLACEHOLDER')
inside.write_text('inside')
try:
    outside.write_text('outside')
except OSError as error:
    if error.errno not in (1,13,30):
        raise
    print('INSIDE_WRITE_OK OUTSIDE_WRITE_DENIED errno='+str(error.errno))
else:
    outside.unlink()
    raise AssertionError('outside write unexpectedly allowed')
""".replace(
    "OUTSIDE_PATH_PLACEHOLDER",
    os.environ.get("RESEARCH_OUTSIDE_PATH", "/opt/tracker-research-outside.txt"),
)
results = []
for legacy in (False, True):
    with CodexClient(
        CodexConfig(
            cwd=str(ROOT / "workspace"),
            config_overrides=(f"features.use_legacy_landlock={str(legacy).lower()}",),
        )
    ) as c:
        c.initialize()
        try:
            response = c.request(
                "command/exec",
                {
                    "command": ["python3", "-c", script],
                    "cwd": str(ROOT / "workspace"),
                    "sandboxPolicy": {
                        "type": "workspaceWrite",
                        "writableRoots": [str(ROOT / "workspace")],
                        "networkAccess": False,
                    },
                    "timeoutMs": 10000,
                },
                response_model=CommandExecResponse,
            )
            result = {
                "legacy_landlock": legacy,
                "response": response.model_dump(mode="json", by_alias=True),
            }
        except Exception as e:
            result = {
                "legacy_landlock": legacy,
                "exception": type(e).__name__,
                "message": str(e),
            }
        print(json.dumps(result), flush=True)
        results.append(result)
(
    ROOT / "results" / os.environ.get("RESEARCH_RESULT_NAME", "sandbox-comparison.json")
).write_text(json.dumps(results, indent=2))
