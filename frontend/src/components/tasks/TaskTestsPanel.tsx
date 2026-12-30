import { taskArtifactUrl } from "@/lib/taskArtifacts";
import { TestRunAttempts } from "@/components/tasks/TestRunAttempts";
import { GitlabTestRunDetails } from "@/components/tasks/GitlabTestRunDetails";
import { CompactDiagnostic } from "@/components/common/feedback/CompactDiagnostic";
import { TestRunResources } from "@/components/tasks/TestRunResources";
import { useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { StatusBadge } from "@/components/ui/status-badge";
import { TEST_RUN_ACTIVE_STATUSES, TEST_TERMINATION_REASON_LABEL, TEST_RUN_STATUS_LABEL, TEST_RUN_STATUS_TONE, TEST_CLEANUP_STATUS_LABEL, TEST_CLEANUP_STATUS_TONE } from "@/lib/labels";
import { Label } from "@/components/ui/label";
import { useRepositories } from "@/hooks/useRepositories";
import { useTaskRepositories } from "@/hooks/useTasks";
import { useStartTestRun, useTestRunAction, useTestRuns, useTestRun } from "@/hooks/useTestRuns";
import { formatDateTime, formatDuration } from "@/lib/utils";
import { toastError } from "@/lib/errors";

const FINALIZATION_PHASE_LABEL = {
  diagnostics: "Сохраняем диагностику", reports: "Сохраняем отчёты",
  cleanup: "Очищаем окружение", done: "Служебное завершение закончено",
};

export function TaskTestsPanel({ taskId, header }: { taskId: string; header?: ReactNode }) {
  const { data: runs, isLoading, error } = useTestRuns(taskId);
  const { data: taskRepositories } = useTaskRepositories(taskId);
  const { data: repositories } = useRepositories();
  const [repositoryId, setRepositoryId] = useState("");
  const [check, setCheck] = useState("");
  const start = useStartTestRun(taskId);
  const action = useTestRunAction(taskId);
  const available = (repositories ?? []).filter((repository) =>
    repository.test_profile && taskRepositories?.some((item) => item.repository_id === repository.id));
  const selected = available.find((item) => item.id === repositoryId) ?? available[0];
  const checks = ["unit_lint", "integration"];
  const selectedCheck = checks.includes(check) ? check : (checks[0] ?? "");
  return <section className="flex min-h-0 min-w-0 w-full flex-col">
    <div className="border-b border-border p-3">{header}</div>
    <div className="flex flex-col gap-4 overflow-auto p-4">
      <div className="flex flex-wrap items-end gap-3">
        <div><Label htmlFor="test-repository">Репозиторий</Label>
          <select id="test-repository" className="rounded border border-border bg-surface p-2" value={selected?.id ?? ""}
            onChange={(e) => setRepositoryId(e.target.value)}>
            {available.map((repository) => <option key={repository.id} value={repository.id}>{repository.name}</option>)}
          </select></div>
        <div><Label htmlFor="test-check">Проверка</Label>
          <select id="test-check" className="rounded border border-border bg-surface p-2" value={selectedCheck} onChange={(e) => setCheck(e.target.value)}>
            {checks.map((name) => <option key={name} value={name}>{name}</option>)}
          </select></div>
        <Button disabled={!selected?.test_profile?.gitlab || !selectedCheck || start.isPending} onClick={() => selected && start.mutate({
          repository_id: selected.id, check: selectedCheck, idempotency_key: crypto.randomUUID(), scope: "full",
        }, { onError: toastError("Не удалось запустить проверку") })}>Запустить полную проверку</Button>
      </div>
      {selected && !selected.test_profile?.gitlab && <p className="text-small text-text-3">Для полного прогона настройте GitLab в репозитории. Точечные проверки доступны через диалог задачи.</p>}
      {!available.length && <p>Профиль тестирования не настроен. Агент может запускать точечные проверки встроенным инструментом.</p>}
      {isLoading && <p>Загрузка прогонов…</p>}
      {error && <p role="alert">Не удалось загрузить прогоны</p>}
      {runs?.map((run) => {
        const summary = run.execution_result?.pytest_summary;
        const coverageFailed = run.execution_result?.command_started && run.execution_result.status === "passed"
          && run.execution_result.exit_code === 0 && summary?.coverage_failed
          && summary.passed > 0 && summary.failed === 0 && summary.errors === 0;
        return <article key={run.id} className="rounded border border-border p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong className="min-w-0 break-words">{repositories?.find((r) => r.id === run.repository_id)?.name} · {run.source === "ci-agent" && run.check === "unit" ? "unit + lint" : run.check}</strong>
          <div className="flex min-w-0 flex-wrap gap-1.5">
            <StatusBadge status={run.status} labels={TEST_RUN_STATUS_LABEL} tones={TEST_RUN_STATUS_TONE} />
            {coverageFailed && <StatusBadge status="check_error" labels={{ check_error: "Порог покрытия не достигнут" }} tones={TEST_RUN_STATUS_TONE} />}
            {run.provider !== "gitlab" && <StatusBadge status={run.cleanup_status} labels={TEST_CLEANUP_STATUS_LABEL} tones={TEST_CLEANUP_STATUS_TONE} />}
          </div>
          {TEST_RUN_ACTIVE_STATUSES.includes(run.status) && <Button variant="secondary" disabled={action.isPending || run.cancel_requested}
            onClick={() => action.mutate({ runId: run.id, action: "stop" }, { onError: toastError("Не удалось остановить прогон") })}>{run.cancel_requested || (action.isPending && action.variables?.runId === run.id && action.variables?.action === "stop")
              ? "Останавливается…" : "Остановить"}</Button>}
          {run.cleanup_status === "failed" && <Button variant="secondary" disabled={action.isPending}
            onClick={() => action.mutate({ runId: run.id, action: "cleanup" }, { onError: toastError("Не удалось повторить очистку") })}>Повторить очистку</Button>}
        </div>
        <p className="text-small text-text-3">Создан: {formatDateTime(run.created_at)} · {run.source === "ci-agent" ? "CI-агент" : run.source === "node" ? "Скрипт-нода" : run.source === "manual" ? "Ручной запуск" : "Агент"}
          {run.exit_code !== null && ` · Код завершения ${run.exit_code}`}</p>
        <dl className="my-2 grid grid-cols-1 gap-x-6 gap-y-1 text-small text-text-3 sm:grid-cols-3">
          <div><dt>Начало</dt><dd>{formatDateTime(run.started_at)}</dd></div>
          <div><dt>Завершение</dt><dd>{formatDateTime(run.finished_at)}</dd></div>
          <div><dt>Длительность</dt><dd>{run.started_at && run.finished_at
            && Number.isFinite(Date.parse(run.finished_at) - Date.parse(run.started_at))
            && Date.parse(run.finished_at) >= Date.parse(run.started_at)
            ? formatDuration((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 1000)
            : "—"}</dd></div>
        </dl>
        {run.remote?.fallback_pending && <p role="status" className="text-small">Проверяем возможность переключения в GitLab. Временный сбой повторяется автоматически, не более трёх попыток.</p>}
        {!run.remote?.fallback_pending && run.execution_result && <div className="min-w-0 break-words text-small">
          <p role="status">{run.execution_result.command_started
            ? run.execution_result.status === "passed" ? "Тесты прошли" : `Результат команды: ${TEST_RUN_STATUS_LABEL[run.execution_result.status] ?? run.execution_result.status}`
            : "Команда тестов не запускалась"}
            {` · ${FINALIZATION_PHASE_LABEL[run.execution_result.phase]}`}</p>
          {run.execution_result.finalization_error && run.execution_result.finalization_error !== run.error
            && <CompactDiagnostic role="alert" text={run.execution_result.finalization_error} />}
        </div>}
        {run.termination_reason && <p className="break-words text-small text-text-3">
          {TEST_TERMINATION_REASON_LABEL[run.termination_reason] ?? run.termination_reason}
        </p>}
        {run.command && <details className="min-w-0">
          <summary className="cursor-pointer text-small text-text-3">Команда проверки</summary>
          <pre className="mt-2 whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-small">{run.command}</pre>
        </details>}
        {!!run.infrastructure_attempts?.length && <details>
          <summary className="cursor-pointer text-small text-text-3">Повторы после сбоев инфраструктуры ({run.infrastructure_attempts.length})</summary>
          {run.infrastructure_attempts.map(attempt => <CompactDiagnostic key={attempt.attempt} className="mt-2"
            text={`Попытка ${attempt.attempt}: ${attempt.error || TEST_TERMINATION_REASON_LABEL[attempt.reason] || "Сбой инфраструктуры"}${attempt.exit_code !== null ? ` · Код завершения ${attempt.exit_code}` : ""}`} />)}
        </details>}
        {run.summary && <p className="whitespace-pre-wrap break-words">{run.summary}</p>}
        {run.summary_error && <p className="text-small text-text-3">
          Сводка модели недоступна. Результат проверки сохранён.
        </p>}
        {!run.remote?.fallback_pending && run.error && <CompactDiagnostic role="alert" text={run.error} />}
        {run.cleanup_error && <CompactDiagnostic role="alert" text={run.cleanup_error} />}
        {run.log_artifact && <a className="text-accent underline" download
          href={taskArtifactUrl(taskId, run.log_artifact)}>
          Скачать полный журнал
        </a>}
        {run.resource_usage?.wait_reason && <p role="status" className="text-small text-text-3">{run.resource_usage.wait_reason}</p>}
        {run.remote?.fallback_reason && <p role="status" className="break-words rounded border border-border p-3 text-small">
          {run.remote.executor_switches ? `Переключение ${run.provider === "gitlab" ? "локально → GitLab TEST_ONLY" : "GitLab → локально"}. ` : "Выбран локальный полный прогон. "}
          Причина: {run.remote.fallback_reason}
        </p>}
        {run.remote?.fallback_warning && <CompactDiagnostic text={run.remote.fallback_warning} />}
        {run.provider === "gitlab" ? <GitlabTestRunDetails run={run} /> : <>
          <TestRunResources resources={run.resource_usage} taskId={taskId} runId={run.id} />
          <TestRunLogs taskId={taskId} runId={run.id} />
        </>}
        <TestRunAttempts run={run} pending={action.isPending} retry={() => action.mutate({ runId: run.id, action: "retry" }, { onError: toastError("Не удалось повторить проверку") })} />
        {run.report_files.length > 0 && <div className="flex flex-wrap gap-3 text-small">
          {run.report_files.map((path) => <a key={path} className="text-accent underline" download
            href={taskArtifactUrl(taskId, path)}>
            {path.split("/").at(-1)}
          </a>)}
        </div>}
      </article>; })}
      {runs?.length === 0 && <p>Проверки ещё не запускались.</p>}
    </div>
  </section>;
}

function TestRunLogs({ taskId, runId }: { taskId: string; runId: string }) {
  const [open, setOpen] = useState(false);
  const { data, isLoading, error } = useTestRun(taskId, runId, open);
  return <details onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer">Логи</summary>
    <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all p-2 text-small">
      {error ? "Не удалось загрузить логи" : isLoading ? "Загрузка…" : data?.logs_cleaned_at ? "Логи удалены по сроку хранения. Итог проверки сохранён." : data?.logs || "Вывод пока отсутствует"}
    </pre>
  </details>;
}
