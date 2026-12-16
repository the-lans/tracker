import { DiskCleanupActions } from "@/components/monitoring/DiskCleanupActions";
import { MonitoringCard } from "@/components/monitoring/MonitoringCard";
import { useDiskUsage } from "@/hooks/useMonitoring";
import { DiskStorageDetails } from "@/components/monitoring/DiskStorageDetails";
import type { DiskUsage } from "@/lib/monitoring.types";
import { cn, formatFileSize, formatRelativeShort } from "@/lib/utils";
import { CARD_DIVIDER } from "@/styles/classes";

/** Свободного места меньше этой доли — предупреждение. */
const LOW_FREE_SPACE_RATIO = 0.1;

function FreeSpace({ usage }: { usage: DiskUsage }) {
  if (usage.free_bytes === null || usage.total_bytes === null) {
    return <span className="text-text-3">неизвестно</span>;
  }
  const low = usage.filesystem_status
    ? ["warning", "critical", "emergency"].includes(usage.filesystem_status.level)
    : usage.total_bytes > 0 && usage.free_bytes / usage.total_bytes < LOW_FREE_SPACE_RATIO;
  return (
    <span className={cn("font-bold tabular-nums", low ? "text-danger-text" : "text-text")}>
      {formatFileSize(usage.free_bytes)} из {formatFileSize(usage.total_bytes)}
    </span>
  );
}

/** Раздел 15.5: размеры volume по последнему замеру, база данных и свободное место. */
export function DiskUsageCard() {
  const { data, isLoading, isError } = useDiskUsage();

  return (
    <MonitoringCard title="Место на диске" isLoading={isLoading} isError={isError}>
      {data && (
        <div className="flex flex-col gap-3">
          {data.filesystem_status && <div className="flex flex-col gap-2 text-small">
            <div className={cn(data.filesystem_status.level !== "normal" && "text-danger-text")}>
              Состояние: {({ normal: "достаточно места", warning: "мало места", critical: "новые сборки ожидают места", emergency: "критически мало места", unknown: "замер недоступен" })[data.filesystem_status.level]}
            </div>
            {data.filesystem_status.filesystems.map((fs) => <div key={fs.path} className="break-all">
              {fs.path}: свободно {formatFileSize(fs.free_bytes)}; inode {fs.free_inodes.toLocaleString()} из {fs.total_inodes.toLocaleString()}
            </div>)}
            <div>Замер файловых систем: {formatRelativeShort(data.filesystem_status.measured_at)}</div>
            {data.filesystem_status.growth_bytes_per_second !== null && <div>Изменение занятого места: {data.filesystem_status.growth_bytes_per_second < 0 ? "−" : "+"}{formatFileSize(Math.abs(data.filesystem_status.growth_bytes_per_second) * 3600)}/ч</div>}
          </div>}
          {data.cleanup && <div className="text-small text-text-2">
            Очистка: {formatRelativeShort(data.cleanup.finished_at)} · свободное место +{formatFileSize(data.cleanup.freed_bytes)} · {data.cleanup.status === "success" ? "успешно" : "есть ошибки"}
            {data.cleanup.steps.some((step) => step.status !== "success") && <details className="mt-1">
              <summary className="cursor-pointer">Ошибки и пропуски очистки</summary>
              {data.cleanup.steps.filter((step) => step.status !== "success").map((step) => <div key={step.step} className="break-words">{step.error || step.reason || "Шаг пропущен"}</div>)}
            </details>}
          </div>}
          <DiskCleanupActions />
          <DiskStorageDetails usage={data} />
          {data.measured_at ? (
            <div className="text-caption text-text-3">Замер: {formatRelativeShort(data.measured_at)}</div>
          ) : (
            <div className="text-caption text-text-3">
              Размеры каталогов ещё не замерены — их считает периодическая задача «Замер места на
              диске».
            </div>
          )}
          <div className={cn("text-body", CARD_DIVIDER)}>
            <span className="text-text-3">Свободно: </span>
            <FreeSpace usage={data} />
          </div>
        </div>
      )}
    </MonitoringCard>
  );
}
