import { useClock } from "@/hooks/useClock";
import { calendarDayKey, formatDateTime, formatMessageDateTime, formatMessageTime } from "@/lib/utils";

const DAY_REFRESH_MS = 60_000;

/** Время сообщения; полная дата доступна в подсказке. */
export function MessageTime({ value, withDate = false }: { value?: string | null; withDate?: boolean }) {
  const now = useClock(DAY_REFRESH_MS, withDate && Boolean(value));
  if (!value || !Number.isFinite(Date.parse(value))) return null;
  return <time dateTime={value} title={formatDateTime(value)} className="shrink-0 whitespace-nowrap text-caption font-normal text-text-3">
    {withDate && calendarDayKey(Date.parse(value)) !== calendarDayKey(now) ? formatMessageDateTime(value) : formatMessageTime(value)}
  </time>;
}
