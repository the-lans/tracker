import { CompactDiagnostic } from "@/components/common/feedback/CompactDiagnostic";
import { useState } from "react";
import { useTestRun } from "@/hooks/useTestRuns";
import type { RunResources } from "@/lib/types";
import { formatDateTime } from "@/lib/utils";

const memory = (bytes: number | null | undefined) => bytes == null ? "—" : `${(bytes / 1024 / 1024).toFixed(1)} МиБ`;
const phaseLabels: Record<string, string> = {
  preparation: "Подготовка", build: "Сборка", builder_cleanup: "Очистка сборщика", tests: "Тесты", reports: "Сохранение отчётов",
};
const componentLabels: Record<string, string> = {
  application: "Приложения и сборки", pool: "Общие БД и Redis", worker: "Исполнитель тестов", agent: "CI-агенты",
};
const cpu = (percent: number | null) => percent === null ? "—" : `${percent.toFixed(1)}%`;

export function TestRunResources({ resources: snapshot, taskId, runId }: {
  resources?: RunResources | null; taskId: string; runId: string;
}) {
  const [open, setOpen] = useState(false);
  const { data, error } = useTestRun(taskId, runId, open);
  const resources = data?.resource_usage ?? snapshot;
  if (!resources) return null;
  const system = resources.system_memory;
  const diagnosis = resources.diagnosis;
  return <>
    {diagnosis && <p className="my-2 break-words text-small" role="status">
      <strong>{phaseLabels[diagnosis.phase] ?? diagnosis.phase}: </strong>{diagnosis.reason}
      {diagnosis.exit_code !== null && ` · Код ${diagnosis.exit_code}`}
    </p>}
    <details className="my-2 min-w-0" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer">Ресурсы контейнеров</summary>
    <div className="mt-2 space-y-3 text-small">
      <p className="text-text-3">
        {resources.finalized ? "Последний снимок" : "Снимок"}: {formatDateTime(resources.measured_at)}.
        Пики RAM, swap и CPU — по выборочным замерам. CPU 100% = одно ядро. Счётчики ограничения CPU накопительные; их время не равно задержке прогона.
        Между замерами короткие пики могут быть пропущены.
      </p>
      {!!resources.phases?.length && <dl className="flex flex-wrap gap-x-4 gap-y-1">
        {resources.phases.map((phase, index) => <div key={`${phase.phase}-${index}`}>
          <dt className="inline">{phaseLabels[phase.phase] ?? phase.phase}: </dt>
          <dd className="inline">{phase.duration_seconds.toFixed(1)} с</dd>
        </div>)}
      </dl>}
      {error && <p role="status">Не удалось загрузить подробную диагностику</p>}
      {resources.executor?.oom_during_attempt && <CompactDiagnostic role="status" text="В контейнере исполнителя зарегистрирован OOM во время этой попытки. Это отдельный замер от приложения тестов." />}
      {!!resources.pytest_failure_count && <div className="min-w-0 text-small">
        <p>Падений pytest: {resources.pytest_failure_count}. Последние ошибки:</p>
        {resources.pytest_failures?.map((failure, index) => <CompactDiagnostic key={index} text={`${failure.nodeid} · ${failure.when}\n${failure.traceback}`} />)}
      </div>}
      {resources.report_diagnostics?.map((message, index) => <CompactDiagnostic key={index} role="status" text={message} />)}
      {resources.collection_error && <CompactDiagnostic role="status" text={resources.collection_error} />}
      {system && <div className="space-y-1 rounded border border-border p-2">
        <p>Тестовая система: RAM {memory(system.ram_bytes)} + swap {memory(system.swap_bytes)}.
          {" "}Всего {memory(system.combined_bytes)}, пик {memory(system.combined_peak_bytes)}.</p>
        <p>Бюджет допуска: {memory(system.budget_bytes)} · Слоты {system.active_runs} / {system.parallel_limit}.</p>
        <p className="text-text-3">Оценки активных прогонов: {memory(system.estimated_runs_bytes)}.
          {" "}На сервере доступно RAM {memory(system.host_available_ram_bytes)}, swap {memory(system.host_free_swap_bytes)}.</p>
        <p className="text-text-3">Бюджет управляет новыми запусками. Linux распределяет память приложения без индивидуального лимита Tracker.</p>
        {system.budget_exceeded && <p role="status" className="text-destructive">Потребление выше бюджета допуска. Это не подтверждение OOM или падения тестов.</p>}
        <ul className="space-y-1">{Object.entries(system.components).map(([kind, value]) => <li key={kind}>
          {componentLabels[kind] ?? kind}: RAM {memory(value.ram_bytes)} + swap {memory(value.swap_bytes)};
          {" "}пик суммы {memory(value.combined_peak_bytes)}.
        </li>)}</ul>
      </div>}
      {!resources.containers.length && <p>Замеров контейнеров пока нет.</p>}
      <div className="max-w-full overflow-x-auto" tabIndex={0} role="region" aria-label="Ресурсы контейнеров">
        <table className="w-full text-left">
          <thead><tr>{["Контейнер", "RAM / пик / лимит", "Swap / пик", "RAM + swap / пик", "CPU / пик / лимит", "Процессы / лимит", "Состояние"].map(
            (title) => <th key={title} className="px-2 py-1 font-medium">{title}</th>,
          )}</tr></thead>
          <tbody>{resources.containers.map((row) => <tr key={row.id} className="border-t border-border align-top">
            <td className="min-w-48 max-w-64 break-all px-2 py-1"><strong>{row.service}</strong><br />{row.name}</td>
            <td className="whitespace-nowrap px-2 py-1">{memory(row.memory_bytes)} / {memory(row.memory_peak_bytes)} / {row.memory_limit_bytes === null ? "Без индивидуального лимита" : memory(row.memory_limit_bytes)}</td>
            <td className="whitespace-nowrap px-2 py-1">{memory(row.swap_bytes)} / {memory(row.swap_peak_bytes)}</td>
            <td className="whitespace-nowrap px-2 py-1">{memory(row.combined_bytes)} / {memory(row.combined_peak_bytes)}</td>
            <td className="whitespace-nowrap px-2 py-1">{cpu(row.cpu_percent)} / {cpu(row.cpu_peak_percent)} / {row.cpu_limit === null ? "—" : `${row.cpu_limit} ядр.`}
              {row.cpu_throttled_usec != null && <span className="block text-text-3">
                Ограничение CPU: {(row.cpu_throttled_usec / 1_000_000).toFixed(1)} с
                {row.cpu_throttled_periods != null && row.cpu_periods != null && ` · ${row.cpu_throttled_periods} / ${row.cpu_periods} периодов`}
              </span>}
            </td>
            <td className="whitespace-nowrap px-2 py-1">{row.pids ?? "—"} / {row.pids_limit ?? "—"}</td>
            <td className="min-w-32 px-2 py-1">{row.status}{row.health && ` · ${row.health}`}
              {row.oom_killed && <strong className="block text-destructive">OOM: нехватка памяти</strong>}
              {row.exit_code !== null && <span className="block">Код {row.exit_code}</span>}
            </td>
          </tr>)}</tbody>
        </table>
      </div>
      {resources.containers.filter((row) => row.error || row.logs).map((row) => <details key={row.id}>
        <summary className="cursor-pointer break-all">Диагностика: {row.service} · {row.name}</summary>
        {row.error && <CompactDiagnostic text={row.error} />}
        {row.logs && <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all p-2">{row.logs}</pre>}
      </details>)}
    </div>
  </details></>;
}
