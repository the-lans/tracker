import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import { tokenCost, tokenCount, type NodeUsageStatistics } from "@/lib/tokenUsage";

function Statistics({ stats, title }: { stats: NodeUsageStatistics; title: string }) {
  return <section className="min-w-0 rounded-lg border border-border p-3" aria-label={title}>
    <div className="flex flex-wrap justify-between gap-2 text-note font-bold"><h3>{title}</h3><span>{tokenCost(stats.totals.cost_usd)}</span></div>
    <dl className="mt-2 grid grid-cols-2 gap-3 text-small sm:grid-cols-3">
      <div><dt className="text-text-3">Запусков</dt><dd className="font-bold tabular-nums">{tokenCount(stats.runs)}</dd></div>
      <div><dt className="text-text-3">Успешных</dt><dd className="tabular-nums">{tokenCount(stats.successful_runs)}</dd></div>
      <div><dt className="text-text-3">С ошибкой</dt><dd className="tabular-nums">{tokenCount(stats.failed_runs)}</dd></div>
      <div><dt className="text-text-3">Входящие · всего</dt><dd className="tabular-nums">{tokenCount(stats.totals.input_tokens)}</dd></div>
      <div><dt className="text-text-3">Исходящие · всего</dt><dd className="tabular-nums">{tokenCount(stats.totals.output_tokens)}</dd></div>
      <div><dt className="text-text-3">Средняя стоимость</dt><dd className="tabular-nums">{tokenCost(stats.average_cost_usd)}</dd></div>
      <div><dt className="text-text-3">Входящие · в среднем</dt><dd className="tabular-nums">{tokenCount(stats.average_input_tokens)}</dd></div>
      <div><dt className="text-text-3">Исходящие · в среднем</dt><dd className="tabular-nums">{tokenCount(stats.average_output_tokens)}</dd></div>
    </dl>
    <p className="mt-2 text-caption text-text-3">Токены записаны для {stats.measured_runs} из {stats.runs} запусков, стоимость — для {stats.priced_runs}. Средний расход рассчитан по измеренным запускам, средняя стоимость — по запускам с рассчитанной ценой, включая приблизительные оценки. Повторные попытки учитываются отдельно.</p>
  </section>;
}

export function NodeUsagePanel({ nodeId, taskId }: { nodeId: string; taskId?: string }) {
  const { data, isPending, isError } = useQuery({
    queryKey: ["node-usage", nodeId, taskId],
    queryFn: () => api.get<{ all_time: NodeUsageStatistics; task: NodeUsageStatistics | null }>(`/nodes/${nodeId}/usage`, { task_id: taskId }),
    staleTime: 15_000,
  });
  if (isPending) return <p role="status" className="text-small text-text-3">Загрузка статистики ноды…</p>;
  if (isError || !data?.all_time) return <p role="status" className="text-small text-text-3">Статистика ноды временно недоступна.</p>;
  return <div className="space-y-2">
    {data.task && <Statistics stats={data.task} title="Нода в этой задаче" />}
    <Statistics stats={data.all_time} title="Нода · все запуски" />
  </div>;
}
