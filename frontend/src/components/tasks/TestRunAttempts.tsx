import { taskArtifactUrl } from "@/lib/taskArtifacts";
import { Button } from "@/components/ui/button";
import { TEST_RUN_STATUS_LABEL, TEST_RUN_ACTIVE_STATUSES } from "@/lib/labels";
import type { TestRun } from "@/lib/types";

export function TestRunAttempts({ run, retry, pending }: { run: TestRun; retry: () => void; pending: boolean }) {
  const active = TEST_RUN_ACTIVE_STATUSES.includes(run.status);
  return <div className="space-y-2">
    {!active && (run.provider === "gitlab" || run.revision) && <Button variant="secondary" disabled={pending || run.cleanup_status !== "done"} onClick={retry}>Повторить проверку</Button>}
    {!!run.attempts?.length && <details><summary className="cursor-pointer">Предыдущие попытки ({run.attempts.length})</summary>
      <ul>{run.attempts.map((attempt, index) => <li key={index} className="break-words text-small">Попытка {index + 1}: {TEST_RUN_STATUS_LABEL[attempt.status] ?? attempt.status}
        {attempt.remote?.web_url && <> · <a className="text-accent underline" href={attempt.remote.web_url} target="_blank" rel="noreferrer">Pipeline</a></>}
        {attempt.log_artifact && <> · <a className="text-accent underline" download href={taskArtifactUrl(run.task_id, attempt.log_artifact)}>Журнал</a></>}
        {attempt.report_files?.map((path) => <span key={path}> · <a className="text-accent underline" download href={taskArtifactUrl(run.task_id, path)}>{path.split("/").pop()}</a></span>)}
      </li>)}</ul>
    </details>}
  </div>;
}
