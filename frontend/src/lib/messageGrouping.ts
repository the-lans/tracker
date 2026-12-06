import { calendarDayKey } from "@/lib/utils";

interface GroupableMessage {
  author: string;
  created_at?: string;
  local_prompt?: string | null;
}

/** Только оформление: исходные сообщения, вложения и реакции остаются отдельными. */
export function continuesMessageGroup(current: GroupableMessage, previous?: GroupableMessage, separator = false): boolean {
  if (!previous || separator || current.local_prompt != null || previous.local_prompt != null || current.author !== previous.author) return false;
  const at = Date.parse(current.created_at ?? "");
  const before = Date.parse(previous.created_at ?? "");
  return Number.isFinite(at) && Number.isFinite(before) && at >= before && at - before <= 60_000
    && calendarDayKey(at) === calendarDayKey(before);
}
