import type { ReactNode } from "react";
import { Button, type ButtonProps } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** Действия справа от поля: подписи зависят от ширины самого блока. */
export function FieldActions({ children, actions, resizePosition }: {
  children: ReactNode; actions: ReactNode; resizePosition: "top" | "bottom";
}) {
  return <div className="@container flex min-h-0 min-w-0 flex-1 flex-col">
    <div className="flex min-w-0 flex-1 items-start gap-2">
      <div className={cn("min-w-0 flex-1", resizePosition === "top" && "self-end")}>{children}</div>
      <div className="flex shrink-0 flex-col gap-2">{actions}</div>
    </div>
  </div>;
}

export function FieldActionButton({ label, icon, className, ...props }: Omit<ButtonProps, "children" | "size"> & {
  label: string; icon: ReactNode;
}) {
  return <Button {...props} aria-label={label} title={props.title ?? label} size="icon"
    className={cn("size-11 min-w-11 short:w-11 @[34rem]:w-auto @[34rem]:short:w-auto @[34rem]:px-3", className)}>
    {icon}<span className="hidden @[34rem]:inline">{label}</span>
  </Button>;
}
