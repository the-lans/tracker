import { useState } from "react";
import { Activity, Check, Circle, CircleAlert, LoaderCircle } from "lucide-react";
import { useAgentActivity } from "@/hooks/useAgentActivity";
import { activityRows, compactActivityRows, type ActivityRow } from "@/lib/agentActivity";
import { NodeLogStatus } from "@/lib/types";

function Row({ row, active, expanded, groups, onExpand }: {
  row: ActivityRow; active: boolean; expanded: Record<string, boolean>; groups: Record<string, boolean>;
  onExpand: (row: ActivityRow, open: boolean) => void;
}) {
  const open = row.id.startsWith("group:")
    ? row.children.some((child) => groups[child.id])
    : expanded[row.id] ?? false;
  const running = active && row.status === "running";
  const unfinished = (row.status === "running" && !active) || row.status === "paused" || row.status === "pending";
  const Icon = running ? LoaderCircle : row.status === "failed" ? CircleAlert : unfinished ? Circle : Check;
  return (
    <details open={open} onToggle={(event) => onExpand(row, event.currentTarget.open)} className="min-w-0 rounded-md">
      <summary className="cursor-pointer py-1 text-note [overflow-wrap:anywhere]">
        <Icon aria-hidden className={`mr-1 inline size-3.5 ${running ? "animate-spin" : ""}`} />
        {row.summary}
        {row.status === "failed" && " — ошибка"}
        {row.status === "stopped" && " — остановлено"}
        {unfinished && " — не завершено"}
        {row.children.length > 0 && <span className="ml-1 text-text-3">(+{row.children.length})</span>}
      </summary>
      {open && <div className="ml-3 border-l border-border pl-3">
        {row.details.map((text, index) => (
          <pre key={index} className="my-2 max-h-64 overflow-auto whitespace-pre-wrap text-small [overflow-wrap:anywhere]">{text}</pre>
        ))}
        {row.children.map((child) => <Row key={child.id} row={child} active={active} expanded={expanded} groups={groups} onExpand={onExpand} />)}
        {row.details.length === 0 && row.children.length === 0 && <p className="text-small">Подробностей нет</p>}
      </div>}
    </details>
  );
}

/** Одно дерево для ленты и подробностей выбранной попытки. */
export function AgentActivity({ taskId, nodeLogId, status, history = false }: {
  taskId: string; nodeLogId: string; status: NodeLogStatus; history?: boolean;
}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [groups, setGroups] = useState<Record<string, boolean>>({});
  const onExpand = (row: ActivityRow, open: boolean) => {
    if (row.id.startsWith("group:")) {
      setGroups((prev) => ({ ...prev, ...Object.fromEntries(row.children.map((child) => [child.id, open])) }));
    } else setExpanded((prev) => prev[row.id] === open ? prev : { ...prev, [row.id]: open });
  };
  const { data, isError, isLoading } = useAgentActivity(taskId, nodeLogId);
  const actualStatus = data?.node_status ?? status;
  const active = actualStatus === NodeLogStatus.RUNNING;
  const waiting = actualStatus === NodeLogStatus.AWAITING_DECISION;
  if (!history && status === NodeLogStatus.SUCCESS) return null;
  if (!history && !data?.events.length && !active && !waiting) return null;
  const rows = activityRows(data?.events ?? []);
  const allRows: ActivityRow[] = [...rows];
  for (let index = 0; index < allRows.length; index++) {
    for (const child of allRows[index].children) allRows.push(child);
  }
  const finished = allRows.filter((row) => row.status && ["success", "failed", "stopped"].includes(row.status)).length;
  const running = allRows.filter((row) => row.status === "running");
  const current = running.at(-1);
  const latest = data?.events.filter((event) => event.kind !== "turn_end").at(-1);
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
      {compactActivityRows(rows, groups).map((row) => <Row key={row.id} row={row} active={active} expanded={expanded} groups={groups} onExpand={onExpand} />)}
    </section>
  );
}
