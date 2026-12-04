import { forwardRef, useImperativeHandle, useRef, useState, type ReactNode, type TextareaHTMLAttributes } from "react";
import { Textarea } from "@/components/ui/input";
import { TextareaResizeHandle } from "@/components/common/inputs/TextareaResizeHandle";
import { cn } from "@/lib/utils";

type ResizableTextareaProps = TextareaHTMLAttributes<HTMLTextAreaElement> & {
  getGrowthBudget?: () => number;
  textOverlay?: ReactNode;
  resizeLabel?: string;
  resizePosition?: "top" | "bottom";
  height?: number;
  onHeightChange?: (height: number) => void;
};

/** Поле чата с общей ручкой изменения высоты мышью, касанием и клавиатурой. */
export const ResizableTextarea = forwardRef<HTMLTextAreaElement, ResizableTextareaProps>(
  ({ getGrowthBudget, textOverlay, resizeLabel, resizePosition = "top", height: controlledHeight, onHeightChange, className, style, ...props }, ref) => {
    const fieldRef = useRef<HTMLTextAreaElement>(null);
    const overlayRef = useRef<HTMLDivElement>(null);
    const [height, setHeight] = useState<number>();
    useImperativeHandle(ref, () => fieldRef.current!, []);
    return (
      <div className="relative min-w-0">
        {textOverlay && <div ref={overlayRef} aria-hidden className={cn(
          "pointer-events-none absolute inset-0 overflow-hidden rounded-md border border-transparent bg-surface p-3 pr-8 text-sm whitespace-pre-wrap break-words",
        )}>{textOverlay}<br /></div>}
        <Textarea {...props} ref={fieldRef} rows={props.rows ?? 2}
          className={cn("block min-h-16 max-h-[55dvh] resize-none pr-8", className)}
          onScroll={event => {
            if (overlayRef.current) overlayRef.current.scrollTop = event.currentTarget.scrollTop;
            props.onScroll?.(event);
          }}
          style={{ ...style, height: controlledHeight ?? height ?? style?.height,
            ...(textOverlay ? { position: "relative", color: "transparent", caretColor: "var(--color-text)", backgroundColor: "transparent" } : {}),
          }} />
        <TextareaResizeHandle getGrowthBudget={getGrowthBudget} fieldRef={fieldRef} onResize={(nextHeight) => { setHeight(nextHeight); onHeightChange?.(nextHeight); }}
          label={resizeLabel} disabled={props.disabled} position={resizePosition} />
      </div>
    );
  },
);
ResizableTextarea.displayName = "ResizableTextarea";

export { TEXTAREA_MIN_HEIGHT } from "@/components/common/inputs/TextareaResizeHandle";
