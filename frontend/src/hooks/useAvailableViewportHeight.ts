import { useLayoutEffect, useState, type RefObject } from "react";

/** Доступная высота панели, в том числе над экранной клавиатурой телефона. */
export function useAvailableViewportHeight(ref: RefObject<HTMLElement | null>, enabled: boolean) {
  const [height, setHeight] = useState<number>();
  useLayoutEffect(() => {
    if (!enabled) return;
    function update() {
      if (!ref.current) return;
      const viewport = window.visualViewport;
      const top = ref.current.getBoundingClientRect().top;
      const visibleTop = viewport?.offsetTop ?? 0;
      const visibleBottom = visibleTop + (viewport?.height ?? window.innerHeight);
      setHeight(Math.max(0, Math.min(window.innerHeight - top, visibleBottom - Math.max(top, visibleTop))));
    }
    update();
    window.addEventListener("resize", update);
    window.visualViewport?.addEventListener("resize", update);
    window.visualViewport?.addEventListener("scroll", update);
    return () => {
      window.removeEventListener("resize", update);
      window.visualViewport?.removeEventListener("resize", update);
      window.visualViewport?.removeEventListener("scroll", update);
    };
  }, [enabled, ref]);
  return enabled ? height : undefined;
}
