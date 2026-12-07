import { useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Button, type ButtonProps } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** Действия справа от поля: подписи зависят от ширины самого блока. */
export function FieldActions({ children, actions, resizePosition, matchActionsHeight = false }: {
  children: ReactNode; actions: ReactNode; resizePosition: "top" | "bottom";
  matchActionsHeight?: boolean;
}) {
  const actionColumn = useRef<HTMLDivElement>(null);
  const [actionHeight, setActionHeight] = useState<number>();
  useLayoutEffect(() => {
    if (!matchActionsHeight) return;
    function measure() {
      const height = actionColumn.current?.getBoundingClientRect().height;
      if (height) setActionHeight(height);
    }
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    if (actionColumn.current) observer?.observe(actionColumn.current);
    return () => observer?.disconnect();
  }, [matchActionsHeight, actions]);
  return <div style={matchActionsHeight ? { "--field-actions-height": `${actionHeight ?? 64}px` } as CSSProperties : undefined} className="@container flex min-h-0 min-w-0 flex-1 flex-col">
    <div className={cn("flex min-w-0 flex-1 gap-2", resizePosition === "top" ? "items-end" : "items-start")}>
      <div className={cn("min-w-0 flex-1", resizePosition === "top" && "self-end", matchActionsHeight && "[&_textarea]:h-[max(var(--field-actions-height),var(--field-min-height,0px))]")}>{children}</div>
      <div ref={actionColumn} className="flex shrink-0 flex-col gap-2">{actions}</div>
    </div>
  </div>;
}

export function FieldActionButton({ label, icon, className, ...props }: Omit<ButtonProps, "children" | "size"> & {
  label: string; icon: ReactNode;
}) {
  return <Button {...props} data-field-action aria-label={label} title={props.title ?? label} size="icon"
    className={cn("size-11 min-w-11 short:w-11 @[34rem]:w-auto @[34rem]:short:w-auto @[34rem]:px-3", className)}>
    {icon}<span className="hidden @[34rem]:inline">{label}</span>
  </Button>;
}
