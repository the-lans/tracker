import { useEffect, useState } from "react";

/** Часы для зависимых от текущего времени подписей; отключённые часы не запускают таймер. */
export function useClock(intervalMs: number, enabled = true): number {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (!enabled) return;
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [enabled, intervalMs]);

  return now;
}
