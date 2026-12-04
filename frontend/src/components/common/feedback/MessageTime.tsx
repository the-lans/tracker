import { formatDateTime, formatMessageTime } from "@/lib/utils";

/** Время сообщения; полная дата доступна в подсказке. */
export function MessageTime({ value }: { value?: string | null }) {
  if (!value || !Number.isFinite(Date.parse(value))) return null;
  return <time dateTime={value} title={formatDateTime(value)} className="shrink-0 whitespace-nowrap text-caption font-normal text-text-3">
    {formatMessageTime(value)}
  </time>;
}
