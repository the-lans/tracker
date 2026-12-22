import { useId, useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { Card, CardTitle } from "@/components/ui/card";

interface Props {
  title: string;
  actions?: ReactNode;
  children: ReactNode;
  storageKey: string;
}

export function StoredTaskCollapsibleCard({ title, actions, children, storageKey }: Props) {
  const contentId = useId();
  const [expanded, setExpanded] = useState(() => {
    try { return localStorage.getItem(storageKey) !== "collapsed"; } catch { return true; }
  });
  const Icon = expanded ? ChevronDown : ChevronRight;
  function toggle() {
    setExpanded(!expanded);
    try { localStorage.setItem(storageKey, expanded ? "collapsed" : "expanded"); } catch { /* Сворачивание работает и без хранилища. */ }
  }
  return <Card role="region" aria-label={title}>
    <CardTitle className={`gap-2 ${expanded ? "" : "mb-0"}`}>
      <button type="button" className="touch-hit flex min-h-8 min-w-0 flex-1 items-center gap-1.5 rounded text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        aria-label={`${expanded ? "Свернуть" : "Развернуть"} блок «${title}»`}
        aria-expanded={expanded} aria-controls={contentId} onClick={toggle}>
        <Icon className="size-4 shrink-0" aria-hidden />
        <span className="min-w-0 break-words">{title}</span>
      </button>
      {actions && <div className="shrink-0">{actions}</div>}
    </CardTitle>
    <div id={contentId} hidden={!expanded}>{children}</div>
  </Card>;
}
