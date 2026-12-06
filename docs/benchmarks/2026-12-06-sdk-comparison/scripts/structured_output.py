import asyncio
import json
from openai_codex import AsyncCodex, CodexConfig, Sandbox, ApprovalMode
from codex_cases import ROOT


async def main():
    schema = {
        "type": "object",
        "properties": {
            "protocol": {"type": "string", "enum": ["tracker-plan-result-v1"]},
            "status": {
                "type": "string",
                "enum": ["completed", "blocked", "needs_input"],
            },
            "summary": {"type": "string"},
        },
        "required": ["protocol", "status", "summary"],
        "additionalProperties": False,
    }
    async with AsyncCodex(CodexConfig(cwd=str(ROOT / "workspace"))) as c:
        t = await c.thread_start(
            model="gpt-6-luna",
            cwd=str(ROOT / "workspace"),
            sandbox=Sandbox.full_access,
            approval_mode=ApprovalMode.deny_all,
        )
        r = await t.run(
            "This is a schema-only test, not a coding task. Return protocol tracker-plan-result-v1, status completed, summary SCHEMA_OK. Do not execute tools.",
            effort="low",
            output_schema=schema,
        )
        result = {"status": str(r.status), "final": r.final_response}
        assert json.loads(r.final_response) == {
            "protocol": "tracker-plan-result-v1",
            "status": "completed",
            "summary": "SCHEMA_OK",
        }
        (ROOT / "results" / "structured-output.json").write_text(
            json.dumps(result, indent=2)
        )
        print(json.dumps(result))


asyncio.run(asyncio.wait_for(main(), timeout=60))
