Publish task changes as a GitHub Pull Request using authorized gh access, separately for each affected repository and cross-link related PRs.
1. Fetch origin; identify the task branch and configured base (normally main). Never publish from the base branch. Check that the diff contains only this task. If foreign commits or divergence require rebasing, report the blocker and use /promt-mr-rebase only when authorized.
2. If an open PR already exists, use /promt-mr-push instead of creating a duplicate. Stage task files and commit using project conventions. If already committed, continue publication.
3. Apply the pipeline policy before each push. Push normally with upstream tracking; never force.
4. Create the PR with gh pr create, the actual base/head, configured assignee (otherwise @me), a short title and concise Russian description covering behavior, actual checks and required deployment/configuration steps. Pass the body through a temporary file outside the repository. Do not enable auto-merge.
5. Read back remote SHA, PR head/base, URL and new-SHA CI. Report branch, base, SHA, PR and CI links briefly. Do not fabricate a dev branch or GitLab MR for this GitHub workflow.

Do not start or repeat tests, lint, type checks, security scans, coverage or benchmarks during publication unless separately requested. Reuse existing results and retrieve CI for the published SHA (read failed jobs for completed runs; disclose missing/running CI); disclose failures, skipped checks and unverified changes in the PR and final report. Assess and disclose material performance or shared-database risks without starting benchmarks. Never weaken checks or bypass server-side requirements. Perform focused verification during implementation within the agreed scope. Publication approval after disclosed failures is sufficient; do not request the same waiver again.
Stage only task files, excluding secrets and temporary files. Follow project commit conventions without AI-authorship markers. Verify uncertain writes before retrying, at most twice. Missing transport, unresolved conflicts and rejected writes remain blockers; report completed steps accurately. Never merge into the primary branch or deploy without separate authorization.

Immediately before push, fetch and recheck the actual target and remote task branch, preserve concurrent commits, inspect the full task diff including untracked files and staged file list, and run git diff --check. Confirm there are no unresolved conflict markers. After rebase, old check results are stale; disclose the unverified state rather than treating them as current. This metadata/diff review does not authorize rerunning tests.

Complete every authorized publication stage for every affected repository; a local commit or prepared URL is not delivery. Return completed only after verified remote publication and all required MR/dev steps. Otherwise return blocked with the unfinished stage, preserving confirmed partial results; use needs_input only for a necessary user decision. No empty commits or duplicate MRs when the required SHA is already published. Further commits/pushes beyond this workflow require a new explicit request.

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
