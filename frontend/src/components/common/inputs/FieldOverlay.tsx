import { useLayoutEffect, useState, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";

interface Placement { left: number; width: number; maxHeight: number; top?: number; bottom?: number }

/** Подсказки закреплённого редактора: не увеличивают его высоту и помещаются в окно. */
export function FieldOverlay({ anchor, children }: {
  anchor: RefObject<HTMLElement | null>;
  children: ReactNode;
}) {
  const [placement, setPlacement] = useState<Placement | null>(null);
  useLayoutEffect(() => {
    function position() {
      const field = anchor.current;
      if (!field) return;
      const rect = field.getBoundingClientRect();
      const viewport = window.visualViewport;
      const height = viewport?.height ?? window.innerHeight;
      const offset = viewport?.offsetTop ?? 0;
      const anchorTop = Math.min(rect.top, height + offset);
      const above = Math.max(0, anchorTop - offset - 8);
      const below = Math.max(0, height + offset - rect.bottom - 8);
      const width = Math.min(Math.max(rect.width, 240), window.innerWidth - 16);
      const next: Placement = {
        left: Math.max(8, Math.min(rect.left, window.innerWidth - width - 8)), width,
        maxHeight: Math.min(height * 0.4, Math.max(above, below)),
        ...(above >= below ? { bottom: window.innerHeight - anchorTop + 4 } : { top: rect.bottom + 4 }),
      };
      setPlacement(previous => previous?.left === next.left && previous?.width === next.width
        && previous?.maxHeight === next.maxHeight && previous?.top === next.top
        && previous?.bottom === next.bottom ? previous : next);
    }
    position();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(position);
    if (anchor.current) observer?.observe(anchor.current);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    window.visualViewport?.addEventListener("resize", position);
    window.visualViewport?.addEventListener("scroll", position);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
      window.visualViewport?.removeEventListener("resize", position);
      window.visualViewport?.removeEventListener("scroll", position);
    };
  }, [anchor]);
  return placement && createPortal(<div data-field-overlay style={placement}
    className="fixed z-50 overflow-y-auto overscroll-contain rounded-md border border-border bg-surface shadow-lg [&>*]:max-h-none">
    {children}
  </div>, document.body);
}
