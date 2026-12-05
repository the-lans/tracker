import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

/** Подпись кнопки со значком; по умолчанию скрывается на телефоне и низком экране. */
export function ButtonLabel({ children, className }: { children: ReactNode; className?: string }) {
  return <span data-button-label className={cn("hidden sm:inline short:hidden", className)}>{children}</span>;
}
