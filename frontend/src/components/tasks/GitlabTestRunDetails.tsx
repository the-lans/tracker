import { CompactDiagnostic } from "@/components/common/feedback/CompactDiagnostic";
import { formatDateTime, formatDuration } from "@/lib/utils";
import type { TestRun } from "@/lib/types";

export function GitlabTestRunDetails({ run }: { run: TestRun }) {
  const remote = run.remote;
  if (!remote) return null;
  const jobs = [...(remote.preparation_jobs ?? []), ...remote.jobs];
  return <div className="min-w-0 space-y-2">
    <p className="break-all text-small text-text-3">GitLab · {run.revision?.slice(0, 12)} · {remote.ref}</p>
    {remote.web_url && <a className="text-accent underline" href={remote.web_url} target="_blank" rel="noreferrer">Открыть pipeline</a>}
    {remote.last_success_at && <p className="text-small text-text-3">Обновлено: {formatDateTime(remote.last_success_at)} · Запросов состояния: {remote.poll_count ?? 0} · Сбоев API: {remote.api_errors ?? 0}</p>}
    {remote.warning && <CompactDiagnostic text={remote.warning} />}
    {!!remote.poll_errors && <p role="status">Не удалось обновить GitLab: повторяем запрос ({remote.poll_errors})</p>}
    <details><summary className="cursor-pointer">Проверки GitLab ({jobs.length})</summary>
      <ul className="min-w-0 space-y-2 py-2">{jobs.map(job => <li key={job.id} className="min-w-0 rounded border border-border p-2 text-small">
        <p className="break-words">{job.name} · {job.coverage_failed ? "Тесты прошли, порог покрытия не достигнут" : gitlabJobLabel(job.status)}</p>
        <p className="text-text-3">Очередь: {job.queued_duration == null ? "—" : formatDuration(job.queued_duration)} · Выполнение: {job.duration == null ? "—" : formatDuration(job.duration)}</p>
        {job.failure_reason && <CompactDiagnostic text={job.failure_reason} />}
        <div className="flex flex-wrap gap-3">
          {job.web_url && <a className="text-accent underline" href={job.web_url} target="_blank" rel="noreferrer">Job и артефакты</a>}
          <a className="text-accent underline" href={`/api/tasks/${run.task_id}/test-runs/${run.id}/gitlab/jobs/${job.id}/log`} download>Скачать журнал</a>
        </div>
      </li>)}</ul>
    </details>
    {remote.report && <p className="text-small">Тестов: {remote.report.total_count} · прошли: {remote.report.success_count} · упали: {remote.report.failed_count} · ошибки: {remote.report.error_count}</p>}
    {remote.report?.failures?.map((failure, index) => <CompactDiagnostic key={index} text={`${failure.name}\n${failure.system_output}`} />)}
  </div>;
}

function gitlabJobLabel(status: string) {
  return ({ created: "Создана", pending: "В очереди", preparing: "Подготовка", running: "Выполняется", success: "Успешно", failed: "Не прошла", canceled: "Остановлена", skipped: "Пропущена", manual: "Ожидает ручного запуска", scheduled: "Запланирована" } as Record<string, string>)[status] ?? status;
}
