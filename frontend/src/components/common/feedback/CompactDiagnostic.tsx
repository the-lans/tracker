import { useState } from "react";
import { ChevronRight } from "lucide-react";
import { PREVIEW_LENGTH } from "@/lib/textPreview";
import { cn } from "@/lib/utils";

/** Диагностика не растягивает карточку; полный текст раскрывается в ограниченной области. */
export function CompactDiagnostic({ text, role, className }: {
  text: string;
  role?: "alert" | "status";
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const compact = text.replace(/\s+/g, " ").trim();
  if (!compact) return null;
  const preview = compact.length > PREVIEW_LENGTH ? `${compact.slice(0, PREVIEW_LENGTH)}…` : compact;
  return <details role={role} className={cn("group/diagnostic min-w-0 text-small", className)}
    onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="flex cursor-pointer list-none items-start gap-1 [&::-webkit-details-marker]:hidden">
      <ChevronRight aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 group-open/diagnostic:rotate-90" />
      <span className="line-clamp-3 [overflow-wrap:anywhere]">{preview}</span>
      <span className="sr-only">Подробности сообщения</span>
    </summary>
    {open && <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere]">{text}</pre>}
  </details>;
}
