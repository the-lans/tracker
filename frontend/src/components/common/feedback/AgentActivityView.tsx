import { useState } from "react";
import { Activity } from "lucide-react";
import { activityRows, compactActivityRows, currentActivityEvents, type ActivityRow, type ActivityPage } from "@/lib/agentActivity";
import { NodeLogStatus } from "@/lib/types";
import { ActivityRowView } from "./ActivityRowView";

/** Одно дерево для ленты и подробностей выбранной попытки. */
export function AgentActivityView({ data, isError, isLoading, status, history = false }: {
  data?: ActivityPage; isError: boolean; isLoading: boolean; status: NodeLogStatus; history?: boolean;
}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [groups, setGroups] = useState<Record<string, boolean>>({});
  const onExpand = (row: ActivityRow, open: boolean) => {
    if (row.id.startsWith("group:")) {
      setGroups((prev) => ({ ...prev, ...Object.fromEntries(row.children.map((child) => [child.id, open])) }));
    } else setExpanded((prev) => prev[row.id] === open ? prev : { ...prev, [row.id]: open });
  };
  // Терминальный статус из ленты сильнее запоздавшего ответа журнала.
  const actualStatus = status === NodeLogStatus.RUNNING ? (data?.node_status ?? status) : status;
  const active = actualStatus === NodeLogStatus.RUNNING;
  const waiting = actualStatus === NodeLogStatus.AWAITING_DECISION;
  if (!history && actualStatus !== NodeLogStatus.RUNNING) return null;
  // Полный журнал остаётся в кеше и доступен в подробностях шага.
  const events = history ? (data?.events ?? []) : currentActivityEvents(data?.events ?? []);
  const rows = activityRows(events);
  const allRows: ActivityRow[] = [...rows];
  for (let index = 0; index < allRows.length; index++) {
    for (const child of allRows[index].children) allRows.push(child);
  }
  const finished = allRows.filter((row) => row.status && ["success", "failed", "stopped"].includes(row.status)).length;
  const running = allRows.filter((row) => row.status === "running");
  const current = running.at(-1);
  const latest = events.filter((event) => event.kind !== "turn_end").at(-1);
  const serviceStatus = latest?.kind === "status" ? latest.summary :
    latest?.kind === "thinking" ? "Модель передала блок рассуждений" :
    latest?.kind === "text" ? "Получен промежуточный текст модели" : null;
  const label = waiting ? "Ожидает решения пользователя" : active ?
    (serviceStatus ?? (running.length > 1 ? `Выполняется операций: ${running.length}` : current ? current.summary : "Ожидаю события модели")) :
    actualStatus === NodeLogStatus.FAILED ? "Выполнение завершилось с ошибкой" :
    actualStatus === NodeLogStatus.STOPPED ? "Выполнение остановлено" : "Выполнение завершено";
  return (
    <section aria-label={history ? "Промежуточная активность" : "Активность агента"}
      className="min-w-0 rounded-lg border border-border bg-surface-2 p-3 text-text-2">
      <div className="flex items-center gap-2 text-note font-semibold"><Activity className="size-4 shrink-0" />
        {history ? "Промежуточная активность" : "Активность агента"}
      </div>
      <p role="status" className="my-1 text-small text-text-3 [overflow-wrap:anywhere]">{label}{finished > 0 && ` · завершено действий: ${finished}`}</p>
      {isError && <p className="text-small">Не удалось загрузить активность. Повторяем подключение.</p>}
      {isLoading && <p className="text-small">Загрузка активности…</p>}
      {data?.state === "deleted" && <p className="text-small">Журнал активности удалён по лимиту хранения</p>}
      {data?.state === "absent" && history && <p className="text-small">Журнал активности для этого шага отсутствует</p>}
      {data?.truncated && <p className="my-1 text-small text-warning-text">Подробная активность сохранена не полностью</p>}
      {rows.length > 0 && <details className="min-w-0">
        <summary className="cursor-pointer py-1 text-small">Действия агента</summary>
        {compactActivityRows(rows, groups).map((row) => <ActivityRowView key={row.id} row={row} active={active} expanded={expanded} groups={groups} onExpand={onExpand} />)}
      </details>}
      {active && <p className="mt-2 text-small motion-safe:animate-pulse">Выполняется…</p>}
    </section>
  );
}
