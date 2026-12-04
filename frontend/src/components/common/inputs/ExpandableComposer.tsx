import { useId, useLayoutEffect, useRef, type ReactNode } from "react";
import { ChevronUp, MessageSquarePlus } from "lucide-react";

/** Общая компактная строка, раскрывающая редактор без потери его состояния. */
export function ExpandableComposer({ label, triggerLabel, preview, icon, open, onOpenChange, children, footer }: {
  label: string; triggerLabel?: string; preview?: string; icon?: ReactNode; open: boolean;
  onOpenChange: (open: boolean) => void; children: ReactNode; footer?: ReactNode;
}) {
  const id = useId();
  const content = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const pendingFocus = useRef<"field" | "trigger" | null>(null);
  useLayoutEffect(() => {
    if (open && pendingFocus.current === "field") content.current?.querySelector("textarea")?.focus();
    if (!open && pendingFocus.current === "trigger") trigger.current?.focus();
    pendingFocus.current = null;
  }, [open]);
  return <div className="flex h-full min-w-0 flex-col">
    {!open && <button ref={trigger} type="button" aria-label={triggerLabel ?? `Открыть поле «${label}»`} aria-expanded={false} aria-controls={id}
      className="flex touch-target w-full min-w-0 items-center gap-2 rounded-lg bg-surface-2 px-3 py-2.5 text-left text-note text-text-3 short:py-1"
      onClick={() => {
        pendingFocus.current = "field";
        onOpenChange(true);
      }}>
      {icon ?? <MessageSquarePlus className="size-3.5 shrink-0" />}
      <span className="min-w-0 truncate">{label}{preview?.trim() ? ` — ${preview.trim()}` : ""}</span>
    </button>}
    <div id={id} ref={content} hidden={!open} className={open ? "flex min-h-0 flex-1 flex-col animate-in fade-in slide-in-from-bottom-1 duration-150 motion-reduce:animate-none" : undefined}>
      {children}
      <div className="mt-2 flex shrink-0 flex-wrap items-center gap-x-4 gap-y-1 [&>button]:min-h-11 short:[&>button]:min-h-9">
      <button type="button" aria-label={`Свернуть поле «${label}»`} aria-expanded={true} aria-controls={id}
        onClick={() => { pendingFocus.current = "trigger"; onOpenChange(false); }}
        className="touch-hit inline-flex items-center gap-1 text-caption text-text-3 hover:text-text-2">
        <ChevronUp className="size-3" /> Свернуть
      </button>
      {footer}
      </div>
    </div>
  </div>;
}
