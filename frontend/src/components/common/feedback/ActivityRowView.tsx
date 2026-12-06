import { Check, Circle, CircleAlert, LoaderCircle } from "lucide-react";
import type { ActivityRow } from "@/lib/agentActivity";

export function ActivityRowView({ row, active, expanded, groups, onExpand }: {
  row: ActivityRow; active: boolean; expanded: Record<string, boolean>; groups: Record<string, boolean>;
  onExpand: (row: ActivityRow, open: boolean) => void;
}) {
  const open = row.id.startsWith("group:")
    ? row.children.some((child) => groups[child.id])
    : expanded[row.id] ?? false;
  const running = active && row.status === "running";
  const unfinished = (row.status === "running" && !active) || row.status === "paused" || row.status === "pending";
  const Icon = running ? LoaderCircle : row.status === "failed" ? CircleAlert : unfinished ? Circle : Check;
  if (row.details.length === 0 && row.children.length === 0) {
    return <p className="py-1 text-note [overflow-wrap:anywhere]">
      <Icon aria-hidden className={`mr-1 inline size-3.5 ${running ? "motion-safe:animate-spin" : ""}`} />
      {row.summary}
      {row.status === "failed" && " — ошибка"}
      {row.status === "stopped" && " — остановлено"}
      {unfinished && " — не завершено"}
    </p>;
  }
  return (
    <details open={open} onToggle={(event) => onExpand(row, event.currentTarget.open)} className="min-w-0 rounded-md">
      <summary className="cursor-pointer py-1 text-note [overflow-wrap:anywhere]">
        <Icon aria-hidden className={`mr-1 inline size-3.5 ${running ? "motion-safe:animate-spin" : ""}`} />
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
        {row.children.map((child) => <ActivityRowView key={child.id} row={child} active={active} expanded={expanded} groups={groups} onExpand={onExpand} />)}
      </div>}
    </details>
  );
}
