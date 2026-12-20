import { useEffect, useRef } from "react";

/** Значок следует непрочитанным чатам и не снимается от фокуса вкладки. */
export function useChatUnreadNotification(unread: boolean) {
  const original = useRef<{ icon: HTMLLinkElement; href: string | null; type: string | null; sizes: string | null; created: boolean } | null>(null);
  useEffect(() => {
    const existing = document.querySelector<HTMLLinkElement>('link[rel~="icon"]');
    const icon = existing ?? document.createElement("link");
    original.current = { icon, href: icon.getAttribute("href"), type: icon.getAttribute("type"), sizes: icon.getAttribute("sizes"), created: !existing };
    if (!existing) { icon.rel = "icon"; document.head.append(icon); }
    return () => {
      const saved = original.current;
      if (!saved) return;
      for (const name of ["href", "type", "sizes"] as const) {
        if (saved[name] === null) icon.removeAttribute(name); else icon.setAttribute(name, saved[name]);
      }
      if (saved.created) icon.remove();
      original.current = null;
    };
  }, []);
  useEffect(() => {
    const saved = original.current;
    if (!saved) return;
    if (unread) {
      saved.icon.href = "/favicon-unread.png"; saved.icon.type = "image/png"; saved.icon.sizes = "32x32";
    } else for (const name of ["href", "type", "sizes"] as const) {
      if (saved[name] === null) saved.icon.removeAttribute(name); else saved.icon.setAttribute(name, saved[name]);
    }
  }, [unread]);
}
