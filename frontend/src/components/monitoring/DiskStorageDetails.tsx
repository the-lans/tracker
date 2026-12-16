import { VOLUME_LABEL } from "@/lib/labels";
import type { DiskUsage } from "@/lib/monitoring.types";
import { formatFileSize } from "@/lib/utils";

function StorageRow({ label, bytes }: { label: string; bytes: number | null }) {
  return <>
    <dt className="min-w-0 break-words text-text-2">{label}</dt>
    <dd className="text-right tabular-nums">{bytes === null ? "—" : formatFileSize(bytes)}</dd>
  </>;
}

const VOLUME_PREVIEW_LIMIT = 20;

const STORAGE_GRID = "grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-1.5 text-body";

export function DiskStorageDetails({ usage }: { usage: DiskUsage }) {
  const docker = usage.docker;
  return <>
    <dl className={STORAGE_GRID}>
      {usage.volumes.map((volume) => (
        <StorageRow key={volume.name} label={VOLUME_LABEL[volume.name]} bytes={volume.size_bytes} />
      ))}
      <StorageRow label="База данных Tracker" bytes={usage.database_bytes} />
      {docker && <>
        <StorageRow label="Docker: слои образов" bytes={docker.image_layers_bytes} />
        <StorageRow label="Docker: кэш сборки" bytes={docker.build_cache_bytes} />
        <StorageRow label="Кэш без использования и общих слоёв" bytes={docker.unused_unshared_cache_bytes} />
        <StorageRow label="Docker: записываемые слои контейнеров" bytes={docker.containers_writable_bytes ?? null} />
        <StorageRow label="Docker: данные volumes" bytes={docker.volumes_bytes ?? null} />
      </>}
    </dl>
    {!!docker?.volumes?.length && <details>
      <summary className="cursor-pointer text-small">Docker volumes: базы, Redis и другие данные</summary>
      <dl className={`${STORAGE_GRID} mt-2`}>
        {docker.volumes.slice(0, VOLUME_PREVIEW_LIMIT).map((volume) => (
          <StorageRow key={volume.name} label={volume.name} bytes={volume.size_bytes} />
        ))}
      </dl>
      {docker.volumes.length > VOLUME_PREVIEW_LIMIT && <p className="mt-2 text-small text-text-3">
        Показаны {VOLUME_PREVIEW_LIMIT} крупнейших из {docker.volumes.length}. Общий размер учитывает все volumes.
      </p>}
    </details>}
    <p className="text-small text-text-3">
      Каталоги и база Tracker могут входить в Docker volumes, а образы и кэш — содержать общие слои.
      Эти размеры нельзя складывать. Кэш тестов включён в репозитории задач.
      Данные Docker относятся ко всему Docker-хосту.
    </p>
    <p className="text-small text-text-3">
      Разбивка не охватывает весь диск: отдельно не замеряются журналы Docker и системы,
      файлы ОС, swap и данные вне каталогов Tracker. «—» означает, что размер недоступен.
    </p>
  </>;
}
