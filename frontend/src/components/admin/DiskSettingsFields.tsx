import { IntegerSettingField } from "@/components/common/inputs/IntegerSettingField";
import { parseIntegerInRange } from "@/lib/integerInput";
import { DISK_FIELDS, parseDiskSettings, type DiskDrafts } from "@/lib/diskSettings";

export function DiskSettingsFields({ drafts, onChange }: { drafts: DiskDrafts; onChange: (drafts: DiskDrafts) => void }) {
  return <>
    <p className="text-small text-text-3">Замер каждые 5 минут, размеры каталогов — раз в час. Очистка сессии сохраняет переписку; срок хранения самого чата удаляет и его сообщения. Активные операции защищены. Срок 0 дней — бессрочно. Для скрытых чатов действуют отдельные сроки.</p>
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
      {DISK_FIELDS.map(([key, label, , min, max]) => <div key={key} className="min-w-0">
        <IntegerSettingField id={key} label={label} draft={drafts[key]} parsed={parseIntegerInRange(drafts[key], min, max)} min={min} max={max} hint="" onChange={(value) => onChange({ ...drafts, [key]: value })} />
      </div>)}
    </div>
    {!parseDiskSettings(drafts) && <p role="alert" className="text-small text-danger-text">Проверьте значения. Пороги: аварийный &lt; приостановка &lt; предупреждение ≤ возобновление.</p>}
    <p className="text-small text-text-3">Лимит применяется отдельно к кешу Docker BuildKit и общему кешу тестовых сборок. Неиспользуемые записи удаляются по давности; активные сборки защищены и могут временно превышать лимит. Сборки дополнительно резервируют место для параллельных запусков.</p>
  </>;
}
