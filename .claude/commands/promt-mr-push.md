Commit task changes and publish them to the existing GitHub PR in each affected repository. No rebase or force push.
1. Verify authorized gh access, the task branch and its open PR. Use its actual base; if no open PR exists, report the blocker and suggest /promt-mr.
2. Fetch origin. Check task-only changes, remote commits missing locally, divergence and PR conflicts. Stop on unresolved conflicts or a required rebase; do not overwrite others' work.
3. Stage only task files and commit using project conventions. If there are no new commits, still verify remote SHA and the existing PR; do not invent a successful push.
4. Apply the pipeline policy before each normal git push origin <branch>; set upstream if needed. Read back remote SHA, PR head/base and CI for that SHA. Preserve PR metadata.
5. Report branch, base, SHA, PR/CI links and blockers briefly. Do not wait for CI unless requested. Further publication requires new authorization.

Do not start or repeat tests, lint, type checks, security scans or benchmarks during publication unless separately requested. Reuse existing results and retrieve CI for the published SHA; disclose failures, skipped checks and unverified changes. Never weaken checks or bypass server-side requirements. Perform focused verification during implementation within the agreed scope. Publication approval after disclosed failures is sufficient; do not request the same waiver again.
Stage only task files, excluding secrets and temporary files. Follow project commit conventions without AI-authorship markers. Verify uncertain writes before retrying, at most twice. Missing transport, unresolved conflicts and rejected writes remain blockers; report completed steps accurately. Never merge into the primary branch or deploy without separate authorization.

Write agent instructions in English. Respond in Russian, briefly: outcome, essential links and material blockers. Use a compact table for multiple repositories; omit routine chronology and repeated requirements.

## GitLab pipeline lifecycle

- Before each authorized push, inspect active and pending pipelines and jobs for the exact GitLab project and destination push ref, including confirmed MR-source mappings. The push ref is not the MR target branch. Use the actual provider for non-GitLab repositories.
- Cancel only confirmed superseded verification runs for older commits of that same ref, including obsolete duplicates. Check SHA, source, jobs and parameters; timestamps alone prove nothing. Preserve every other branch, project and service, including parallel tasks.
- Never interrupt running deployments, migrations, rollbacks or required release runs, including pipelines containing such jobs. Preserve uncertain runs and distinct required test profiles or child pipelines.
- Read back every cancellation result. Report actual status and missing permissions; completed runs are not canceled runs. Do not wait merely for superseded checks to finish. Required gates remain mandatory.
- After push, verify remote SHA and CI for that exact SHA/ref. Preserve all checks of the published SHA. Recheck only the same project/ref for late superseded runs of older commits, applying the same safeguards and readback.
- If push fails, reread the remote ref and disclose canceled runs and missing checks for its current SHA. Report affected pipeline links, ref, SHA, reason and actual outcome briefly.
- This policy does not authorize push, merge or deployment, replace required checks, or disable CI. Review/comment-only work is read-only. Missing access must be reported honestly.

Example: pushing service/dev affects only superseded service/dev checks; pushing a task branch affects only that task branch.
