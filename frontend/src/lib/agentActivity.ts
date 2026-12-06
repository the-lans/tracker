import { NodeLogStatus } from "@/lib/types";

export interface ActivityEvent {
  sequence: number;
  event_id: string;
  kind: "status" | "text" | "thinking" | "tool_start" | "tool_finish" | "tool_progress" | "turn_end";
  summary: string;
  status?: "running" | "success" | "failed" | "stopped" | "paused" | "pending";
  parent_id?: string | null;
  tool_call_id?: string;
  details?: string;
  details_truncated?: boolean;
  timestamp: string;
}

export interface ActivityPage {
  node_log_id: string;
  node_status: NodeLogStatus;
  state: "absent" | "deleted" | "available";
  truncated: boolean;
  last_sequence: number;
  next_after: number;
  has_more: boolean;
  events: ActivityEvent[];
}

export interface ActivityRow {
  id: string;
  parentId?: string | null;
  summary: string;
  status?: string;
  details: string[];
  children: ActivityRow[];
}

const TOOL_LABELS: Record<string, string> = {
  Read: "Чтение файла", Edit: "Изменение файла", Write: "Запись файла",
  Bash: "Выполнение команды", Grep: "Поиск по содержимому", Glob: "Поиск файлов",
  Agent: "Работа субагента", Task: "Работа субагента", AskUserQuestion: "Вопрос пользователю",
  ExitPlanMode: "Согласование плана", Skill: "Выполнение навыка",
};

export const activityLabel = (summary: string) => TOOL_LABELS[summary] ?? summary;

/** Текущая фаза начинается после последнего завершённого хода SDK. */
export function currentActivityEvents(events: ActivityEvent[]): ActivityEvent[] {
  for (let index = events.length - 1; index >= 0; index--) {
    if (events[index].kind === "turn_end") return events.slice(index + 1);
  }
  return events;
}

/** Связи только из SDK; соседство и время не создают вымышленных родителей. */
export function activityRows(events: ActivityEvent[]): ActivityRow[] {
  const rows = new Map<string, ActivityRow>();
  for (const event of events) {
    if (event.kind === "turn_end") continue;
    const id = event.tool_call_id ?? event.event_id;
    let row = rows.get(id);
    if (!row) {
      row = { id, summary: event.summary, details: [], children: [] };
      rows.set(id, row);
    }
    if (event.kind !== "tool_finish") {
      row.summary = activityLabel(event.summary);
      if ("parent_id" in event) row.parentId = event.parent_id;
    }
    if (event.status) row.status = event.status;
    if (event.details) {
      row.details.push(event.details + (event.details_truncated ? "\n[Подробности сокращены]" : ""));
    }
  }
  const roots: ActivityRow[] = [];
  for (const row of rows.values()) {
    const parent = row.parentId && rows.get(row.parentId);
    // Защита от некорректного циклического отношения провайдера.
    let ancestor = parent;
    const seen = new Set([row.id]);
    while (ancestor && !seen.has(ancestor.id)) {
      seen.add(ancestor.id);
      ancestor = ancestor.parentId ? rows.get(ancestor.parentId) : undefined;
    }
    if (parent && !ancestor) parent.children.push(row);
    else roots.push(row);
  }
  return roots;
}

/** Последовательность завершённых инструментов — одна строка, как в компактном CLI. */
export function compactActivityRows(
  rows: ActivityRow[], choices: Record<string, boolean> = {},
): ActivityRow[] {
  const result: ActivityRow[] = [];
  let completed: ActivityRow[] = [];
  let choice: boolean | undefined;
  function flush() {
    if (completed.length > 1) {
      const errors = completed.filter((row) => row.status === "failed").length;
      result.push({ id: `group:${completed[0].id}`,
        summary: `Выполнено действий: ${completed.length}${errors ? ` · ошибок: ${errors}` : ""}`,
        children: completed, details: [] });
    } else result.push(...completed);
    completed = [];
    choice = undefined;
  }
  for (const row of rows) {
    if (row.status === "success" || row.status === "failed") {
      const next = choices[row.id];
      // Ручное раскрытие/закрытие соседних групп не теряется при их сближении.
      if (choice !== undefined && next !== undefined && next !== choice) flush();
      if (next !== undefined) choice = next;
      completed.push(row);
    }
    else { flush(); result.push(row); }
  }
  flush();
  return result;
}
