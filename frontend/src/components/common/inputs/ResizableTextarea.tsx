import { forwardRef, useImperativeHandle, useRef, useState, type ReactNode, type TextareaHTMLAttributes } from "react";
import { X } from "lucide-react";
import { Textarea } from "@/components/ui/input";
import { TextareaResizeHandle } from "@/components/common/inputs/TextareaResizeHandle";
import { cn } from "@/lib/utils";

type ResizableTextareaProps = TextareaHTMLAttributes<HTMLTextAreaElement> & {
  getGrowthBudget?: () => number;
  textOverlay?: ReactNode;
  bottomLeftAction?: ReactNode;
  resizeLabel?: string;
  resizePosition?: "top" | "bottom";
  height?: number;
  onHeightChange?: (height: number) => void;
  onClear?: () => void;
  clearLabel?: string;
};

/** Поле чата с общей ручкой изменения высоты мышью, касанием и клавиатурой. */
export const ResizableTextarea = forwardRef<HTMLTextAreaElement, ResizableTextareaProps>(
  ({ getGrowthBudget, textOverlay, bottomLeftAction, resizeLabel, resizePosition = "top", height: controlledHeight, onHeightChange, onClear, clearLabel = "Очистить текст", className, style, ...props }, ref) => {
    const fieldRef = useRef<HTMLTextAreaElement>(null);
    const overlayRef = useRef<HTMLDivElement>(null);
    const [height, setHeight] = useState<number>();
    useImperativeHandle(ref, () => fieldRef.current!, []);
    return (
      <div className="relative min-w-0">
        {/* Невидимый символ сохраняет завершающий перенос без лишней строки от br. */}
        {textOverlay && <div ref={overlayRef} aria-hidden className={cn(
          "pointer-events-none absolute inset-0 overflow-hidden rounded-md border border-transparent bg-surface px-3 py-2 pr-8 text-sm whitespace-pre-wrap break-words",
          className, "min-h-0 max-h-none", bottomLeftAction && "pb-12", onClear && "pr-8",
        )} style={{ ...style, scrollbarGutter: "stable" }}>{textOverlay}{"\u200b"}</div>}
        <Textarea {...props} ref={fieldRef} rows={props.rows ?? 2}
          className={cn("block min-h-16 max-h-[55dvh] resize-none pr-8", className, onClear && "pr-8", bottomLeftAction && "min-h-24 pb-12")}
          onScroll={event => {
            if (overlayRef.current) {
              overlayRef.current.scrollTop = event.currentTarget.scrollTop;
              overlayRef.current.scrollLeft = event.currentTarget.scrollLeft;
            }
            props.onScroll?.(event);
          }}
          style={{ ...style, scrollbarGutter: "stable", height: controlledHeight ?? height ?? style?.height,
            ...(textOverlay ? { position: "relative", color: "transparent", caretColor: "var(--color-text)", backgroundColor: "transparent" } : {}),
          }} />
        {bottomLeftAction && <div className="absolute bottom-1 left-2 z-10 inline-flex max-w-[calc(100%-3rem)] items-center gap-1">{bottomLeftAction}</div>}
        {onClear && <button type="button" aria-label={clearLabel} title={clearLabel}
          disabled={props.disabled || props.readOnly || !props.value}
          className={cn("absolute right-0 flex size-7 items-center justify-center rounded border border-border bg-surface-2 text-text-2 hover:bg-accent-tint hover:text-accent focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-40 disabled:cursor-default", resizePosition === "top" ? "top-8" : "bottom-8")}
          onClick={() => { onClear(); fieldRef.current?.focus(); }}>
          <X className="size-3.5" aria-hidden="true" />
        </button>}
        <TextareaResizeHandle getGrowthBudget={getGrowthBudget} fieldRef={fieldRef} onResize={(nextHeight) => { setHeight(nextHeight); onHeightChange?.(nextHeight); }}
          label={resizeLabel} disabled={props.disabled} position={resizePosition} />
      </div>
    );
  },
);
ResizableTextarea.displayName = "ResizableTextarea";

export { TEXTAREA_MIN_HEIGHT } from "@/components/common/inputs/TextareaResizeHandle";
