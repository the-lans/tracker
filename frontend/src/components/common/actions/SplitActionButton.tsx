import { useRef, type ReactNode } from "react";
import { Button, type ButtonProps } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger } from "@/components/ui/select";
import { cn } from "@/lib/utils";

export interface SplitAction<Value extends string> {
  value: Value;
  label: string;
  title?: string;
  icon?: ReactNode;
  disabled?: boolean;
}

interface SplitActionButtonProps<Value extends string> {
  actions: readonly SplitAction<Value>[];
  value: Value;
  onValueChange: (value: Value) => void;
  onAction: (value: Value) => void;
  label: string;
  menuLabel?: string;
  disabled?: boolean;
  variant?: ButtonProps["variant"];
  size?: "default" | "sm";
  className?: string;
  iconOnlyOnMobile?: boolean;
}

/** Выбор меняет основное действие; только основная часть кнопки его запускает. */
export function SplitActionButton<Value extends string>({
  actions, value, onValueChange, onAction, label, menuLabel = "Выбрать действие",
  disabled = false, variant = "secondary", size = "default", className, iconOnlyOnMobile = false,
}: SplitActionButtonProps<Value>) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const pointerInteraction = useRef(false);
  const selected = actions.find((action) => action.value === value);
  if (!selected) return null;

  return (
    <Button asChild variant={variant} size={size} className={cn(
      "group/split h-auto max-w-full min-w-0 gap-0 p-0 has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-accent",
      className,
    )}>
      <div role="group" aria-label={label}
        onPointerDownCapture={() => { pointerInteraction.current = true; }}
        onKeyDownCapture={() => { pointerInteraction.current = false; }}>
        <button type="button" aria-label={selected.label} title={selected.title ?? selected.label}
          disabled={disabled || selected.disabled} onClick={() => onAction(selected.value)}
          className={cn(
            "flex touch-target min-w-0 items-center justify-center gap-2 rounded-l-md bg-transparent text-inherit focus-visible:outline-none disabled:pointer-events-none disabled:opacity-50",
            size === "sm" ? "px-2 py-1" : "px-2.5 py-2 short:py-1",
            iconOnlyOnMobile && selected.icon && "max-sm:aspect-square max-sm:px-2 short:aspect-square short:px-2",
          )}>
          {selected.icon}
          <span className={cn("truncate", iconOnlyOnMobile && selected.icon && "hidden sm:inline short:hidden")}>{selected.label}</span>
        </button>
        <Select value={value} disabled={disabled || actions.length < 2} onValueChange={(next) => {
          const action = actions.find((item) => item.value === next && !item.disabled);
          if (action) onValueChange(action.value);
        }}>
          <SelectTrigger ref={triggerRef} aria-label={menuLabel} title={menuLabel}
            className={cn(
              "h-auto w-8 min-w-8! shrink-0 self-stretch justify-center rounded-l-none border-0 border-l border-current/20 bg-transparent px-1.5 text-inherit focus-visible:outline-none [&_svg]:text-current",
              size === "sm" ? "py-1" : "py-2 short:py-1",
            )} />
          <SelectContent align="end" onCloseAutoFocus={(event) => {
            if (pointerInteraction.current) {
              event.preventDefault();
              triggerRef.current?.blur();
            }
          }}>
            {actions.map((action) => <SelectItem key={action.value} value={action.value} disabled={action.disabled}>
              {action.label}
            </SelectItem>)}
          </SelectContent>
        </Select>
      </div>
    </Button>
  );
}
