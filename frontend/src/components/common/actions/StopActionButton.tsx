import { LoaderCircle, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ButtonLabel } from "./ButtonLabel";
import { cn } from "@/lib/utils";
import { HEADER_BUTTON } from "@/styles/classes";

const DANGER_CLASS =
  "border-danger/50 bg-danger-tint text-danger-text hover:border-danger hover:bg-danger-tint hover:text-danger-text";

/** Общее оформление остановки в заголовках задачи и переписки. */
export function StopActionButton({ label, ariaLabel = label, title, disabled, pending = false, danger = true, compact = false, onClick }: {
  label: string; ariaLabel?: string; title: string; disabled?: boolean;
  pending?: boolean; danger?: boolean; compact?: boolean; onClick: () => void;
}) {
  return <Button type="button" variant="outline" size={compact ? "containerResponsive" : undefined}
    className={cn(!compact && [HEADER_BUTTON, "h-auto shrink-0 [&_svg]:size-3.5"], danger && DANGER_CLASS)}
    aria-label={ariaLabel} aria-busy={pending || undefined} title={title}
    disabled={disabled || pending} onClick={onClick}>
    {pending ? <LoaderCircle aria-hidden="true" className="size-3.5 motion-safe:animate-spin" />
      : <Square aria-hidden="true" className="size-3.5" />}
    <ButtonLabel className={compact ? "inline short:inline" : undefined}>{label}</ButtonLabel>
  </Button>;
}
