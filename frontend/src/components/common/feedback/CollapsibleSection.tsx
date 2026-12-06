import { useId, useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { Badge } from "@/components/ui/badge";

/** Независимая секция списка; недоступное хранилище не мешает её открывать. */
export function CollapsibleSection({ title, count, storageKey, children }: {
  title: string; count: number; storageKey: string; children: ReactNode;
}) {
  const id = useId();
  const [expanded, setExpanded] = useState(() => {
    try { return localStorage.getItem(storageKey) !== "collapsed"; } catch { return true; }
  });
  const Icon = expanded ? ChevronDown : ChevronRight;
  return <section aria-label={title} className="flex min-w-0 flex-col gap-1">
    <button type="button" aria-expanded={expanded} aria-controls={id} onClick={() => {
      setExpanded(!expanded);
      try { localStorage.setItem(storageKey, expanded ? "collapsed" : "expanded"); } catch { /* Состояние остаётся доступным в текущем окне. */ }
    }} className="flex min-h-11 items-center justify-between gap-2 px-2 py-2 text-caption font-bold uppercase tracking-wide text-text-3">
      <span className="flex min-w-0 items-center gap-1"><Icon className="size-3.5 shrink-0" aria-hidden />{title}</span><Badge>{count}</Badge>
    </button>
    <div id={id}>{expanded && children}</div>
  </section>;
}
