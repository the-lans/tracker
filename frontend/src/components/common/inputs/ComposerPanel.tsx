import type { HTMLAttributes } from "react";
import { cn } from "@/lib/utils";

/** Общая граница между перепиской и полями ввода с действиями. */
export function ComposerPanel({ className, ...props }: HTMLAttributes<HTMLDivElement>) {
  return <div {...props} className={cn("border-t border-border bg-surface", className)} />;
}
