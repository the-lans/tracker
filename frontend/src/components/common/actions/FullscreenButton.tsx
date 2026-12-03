import { Maximize2, Minimize2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";

/** Общая кнопка разворачивания панели чата. */
export function FullscreenButton({ fullscreen, onClick, className }: {
  fullscreen: boolean;
  onClick: () => void;
  className?: string;
}) {
  const label = fullscreen ? "Свернуть ленту" : "Развернуть ленту на весь экран";
  return (
    <Button variant="ghost" size="icon" onClick={onClick} aria-label={label}
      title={label} aria-pressed={fullscreen}
      className={cn("touch-hit ml-auto shrink-0 xl:size-7 xl:min-h-0! xl:min-w-0!", className)}>
      {fullscreen ? <Minimize2 className="size-4" /> : <Maximize2 className="size-4" />}
    </Button>
  );
}
