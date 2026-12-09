import { CompactDiagnostic } from "@/components/common/feedback/CompactDiagnostic";
import { useState } from "react";
import { useTestRun } from "@/hooks/useTestRuns";
import type { RunResources } from "@/lib/types";
import { formatDateTime } from "@/lib/utils";

const memory = (bytes: number | null) => bytes === null ? "—" : `${(bytes / 1024 / 1024).toFixed(1)} МБ`;
const cpu = (percent: number | null) => percent === null ? "—" : `${percent.toFixed(1)}%`;

export function TestRunResources({ resources: snapshot, taskId, runId }: {
  resources?: RunResources | null; taskId: string; runId: string;
}) {
  const [open, setOpen] = useState(false);
  const { data, error } = useTestRun(taskId, runId, open);
  const resources = data?.resource_usage ?? snapshot;
  if (!resources) return null;
  return <details className="my-2 min-w-0" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer">Ресурсы контейнеров</summary>
    <div className="mt-2 space-y-3 text-small">
      <p className="text-text-3">
        {resources.finalized ? "Последний снимок" : "Снимок"}: {formatDateTime(resources.measured_at)}.
        Пики RAM и CPU — по выборочным замерам. CPU 100% = одно ядро.
        Между замерами короткие пики могут быть пропущены.
      </p>
      {error && <p role="status">Не удалось загрузить подробную диагностику</p>}
      {resources.collection_error && <CompactDiagnostic role="status" text={resources.collection_error} />}
      {!resources.containers.length && <p>Замеров контейнеров пока нет.</p>}
      <div className="max-w-full overflow-x-auto" tabIndex={0} role="region" aria-label="Ресурсы контейнеров">
        <table className="w-full text-left">
          <thead><tr>{["Контейнер", "RAM / пик / лимит", "CPU / пик / лимит", "Процессы / лимит", "Состояние"].map(
            (title) => <th key={title} className="px-2 py-1 font-medium">{title}</th>,
          )}</tr></thead>
          <tbody>{resources.containers.map((row) => <tr key={row.id} className="border-t border-border align-top">
            <td className="min-w-48 max-w-64 break-all px-2 py-1"><strong>{row.service}</strong><br />{row.name}</td>
            <td className="whitespace-nowrap px-2 py-1">{memory(row.memory_bytes)} / {memory(row.memory_peak_bytes)} / {memory(row.memory_limit_bytes)}</td>
            <td className="whitespace-nowrap px-2 py-1">{cpu(row.cpu_percent)} / {cpu(row.cpu_peak_percent)} / {row.cpu_limit === null ? "—" : `${row.cpu_limit} ядр.`}</td>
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
  </details>;
}
