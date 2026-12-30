Publish the already identified review remarks as separate Russian comments on the current GitHub PR. Do not perform another review or change code.
1. Resolve the PR from an explicit link or task context and authorized gh access. Ask only if multiple candidates remain ambiguous.
2. Read current PR head, diff and changed files. Anchor each actionable remark to the correct current diff line using the GitHub review API. Use a general comment only when no valid inline anchor exists.
3. Explain the problem, impact and proposed fix briefly and respectfully. Do not mention agent instruction files or their names as justification; state the actual requirement.
4. Verify each created comment by ID/link. Recheck remote state before retrying an uncertain write; never claim an unconfirmed comment was posted.
5. Report the PR link, counts of inline/general comments and blockers. No commit, push, CI cancellation, test run or merge is authorized. Existing CI may be read without waiting.

Write prompts in English and user-facing output in Russian. Keep descriptive Markdown documentation in Russian. Be concise without dropping requirements, exceptions, variables or required links; remove repetition only.

## GitLab pipeline lifecycle

- Before each authorized push, inspect active and pending pipelines and jobs for the exact GitLab project and destination push ref, including confirmed MR-source mappings. The push ref is not the MR target branch. Use the actual provider for non-GitLab repositories.
- Cancel only confirmed superseded verification runs for older commits of that same ref, including obsolete duplicates. Never cancel checks of the SHA being published, even before push. Check SHA, source, jobs and parameters; timestamps alone prove nothing. Preserve every other branch, project and service, including parallel tasks.
- Never interrupt running deployments, migrations, rollbacks or required release runs, including pipelines containing such jobs. Preserve uncertain runs and distinct required test profiles or child pipelines.
- Read back every cancellation result within a bounded timeout. Report actual status and missing permissions; completed runs are not canceled runs. Do not wait merely for superseded checks to finish. Required gates remain mandatory.
- After push, verify remote SHA and CI for that exact SHA/ref. Preserve all checks of the published SHA. Recheck only the same project/ref for late superseded runs of older commits, applying the same safeguards and readback.
- If push fails, reread the remote ref and disclose canceled runs and missing checks for its current SHA. Report affected pipeline links, ref, SHA, reason and actual outcome briefly.
- This policy does not authorize push, merge or deployment, replace required checks, or disable CI. Review/comment-only work is read-only. Use authorized integrations. Report the exact project and missing read/jobs/cancel permission; do not claim unconfirmed cancellation.

Example: pushing service/dev affects only superseded service/dev checks; pushing a task branch affects only that task branch.
