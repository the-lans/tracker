import { parseIntegerInRange } from "@/lib/integerInput";
import type { SystemSettings } from "@/lib/types";

export const DISK_FIELDS = [
  ["disk_build_reserve_gib", "Дополнительный дисковый резерв на одну сборку, ГиБ", 3, 1, 1024],
  ["disk_warning_gib", "Предупреждение: свободно меньше, ГиБ", 10, 1, 1024],
  ["disk_critical_gib", "Приостановка новых сборок: свободно меньше, ГиБ", 5, 1, 1024],
  ["disk_emergency_gib", "Аварийный остаток, ГиБ", 2, 1, 1024],
  ["disk_recovery_gib", "Возобновление сборок: свободно не меньше, ГиБ", 10, 1, 1024],
  ["disk_cleanup_interval_hours", "Интервал очистки, ч", 1, 1, 168],
  ["disk_build_cache_max_gib", "Целевой остаток каждого кеша сборок, ГиБ", 2, 1, 1024],
  ["disk_stopped_container_hours", "Хранение остановленных временных контейнеров, ч", 24, 1, 8760],
  ["session_temp_retention_hours", "Хранение временных файлов неактивных сессий, ч", 24, 1, 8760],
  ["task_session_retention_days", "Хранение сессий задач после архивирования, дней", 180, 0, 3650],
  ["chat_session_retention_days", "Хранение сессии неактивного чата, дней", 180, 0, 3650],
  ["chat_history_retention_days", "Хранение самого неактивного видимого чата, дней", 180, 0, 3650],
] as const;
export type DiskField = typeof DISK_FIELDS[number][0];
export type DiskDrafts = Record<DiskField, string>;

export function diskDrafts(values: SystemSettings): DiskDrafts {
  return Object.fromEntries(DISK_FIELDS.map(([key, , fallback]) => [key, String(values[key] ?? fallback)])) as DiskDrafts;
}

export function parseDiskSettings(drafts: DiskDrafts): Partial<SystemSettings> | null {
  const values: Partial<Record<DiskField, number>> = {};
  for (const [key, , , min, max] of DISK_FIELDS) {
    const parsed = parseIntegerInRange(drafts[key], min, max);
    if (!parsed.valid) return null;
    values[key] = parsed.value;
  }
  if (!(values.disk_emergency_gib! < values.disk_critical_gib! && values.disk_critical_gib! < values.disk_warning_gib! && values.disk_warning_gib! <= values.disk_recovery_gib!)) return null;
  return values;
}
