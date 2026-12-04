import { useRef, type RefObject } from "react";
import { Grip } from "lucide-react";
import { cn } from "@/lib/utils";

export const TEXTAREA_MIN_HEIGHT = 64;

export function TextareaResizeHandle({ fieldRef, onResize, label = "Изменить высоту поля ввода", disabled, position = "top", getGrowthBudget }: {
  fieldRef: RefObject<HTMLTextAreaElement | null>;
  onResize: (height: number) => void;
  label?: string;
  disabled?: boolean;
  position?: "top" | "bottom";
  getGrowthBudget?: () => number;
}) {
  const drag = useRef<{ pointerId: number; y: number; height: number; position: "top" | "bottom" } | null>(null);

  function resize(height: number) {
    const current = fieldRef.current?.getBoundingClientRect().height ?? TEXTAREA_MIN_HEIGHT;
    const available = getGrowthBudget ? current + Math.max(0, getGrowthBudget()) : Infinity;
    onResize(Math.max(TEXTAREA_MIN_HEIGHT, Math.min(height, available, Math.max(TEXTAREA_MIN_HEIGHT, window.innerHeight * 0.55))));
  }

  return (
    <button
      type="button"
      aria-label={label}
      disabled={disabled}
      title="Потяните вверх или вниз; с клавиатуры используйте стрелки"
      className={cn("absolute right-0 flex size-7 touch-none cursor-ns-resize items-center justify-center text-text-3 hover:bg-surface-2 hover:text-text focus-visible:outline-2 focus-visible:outline-accent", position === "top" ? "top-0 rounded-tr-md" : "bottom-0 rounded-br-md")}
      onPointerDown={(event) => {
        if (event.button !== 0 || !fieldRef.current) return;
        event.preventDefault();
        drag.current = { pointerId: event.pointerId, y: event.clientY, height: fieldRef.current.getBoundingClientRect().height, position };
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={(event) => {
        if (drag.current?.pointerId === event.pointerId) resize(drag.current.height + (event.clientY - drag.current.y) * (drag.current.position === "bottom" ? 1 : -1));
      }}
      onPointerUp={(event) => { if (drag.current?.pointerId === event.pointerId) drag.current = null; }}
      onPointerCancel={() => { drag.current = null; }}
      onLostPointerCapture={() => { drag.current = null; }}
      onKeyDown={(event) => {
        if ((event.key !== "ArrowUp" && event.key !== "ArrowDown") || !fieldRef.current) return;
        event.preventDefault();
        resize(fieldRef.current.getBoundingClientRect().height + (event.key === "ArrowDown" ? 24 : -24) * (position === "bottom" ? 1 : -1));
      }}
    >
      <Grip className="size-4" aria-hidden="true" />
    </button>
  );
}
