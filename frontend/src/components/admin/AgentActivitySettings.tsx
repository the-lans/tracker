import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { formatFileSize } from "@/lib/utils";

export function AgentActivitySettings({ draft, onChange }: { draft: string; onChange: (value: string) => void }) {
  const { data } = useQuery({
    queryKey: ["agent-activity-usage"],
    queryFn: () => api.get<{ payload_bytes: number; limit_bytes: number }>("/system-settings/agent-activity-usage"),
    refetchInterval: 10000,
  });
  return (
    <fieldset className="flex flex-col gap-2 border-t border-border pt-3">
      <legend className="text-body font-bold">Активность агента</legend>
      <Label htmlFor="agent-activity-limit">Общий лимит истории активности, МБ</Label>
      <Input id="agent-activity-limit" type="number" min={1} max={1048576} step={1} required
        value={draft} onChange={(event) => onChange(event.target.value)} />
      <p className="text-small text-text-3">
        {data?.payload_bytes !== undefined ? `Использовано ${formatFileSize(data.payload_bytes)} из ${formatFileSize(data.limit_bytes)}.` : "Загрузка использования…"}
        {" "}Учитываются промежуточный текст, рассуждения и сохранённые сведения об инструментах.
        1 МБ = 1 048 576 байт UTF-8 сериализованных данных; индексы PostgreSQL, WAL и резервные копии не учитываются.
      </p>
      <p className="text-small text-text-3">При заполнении удаляются старейшие журналы завершённых ходов.
        20% объёма зарезервировано для кратких событий; при нехватке места подробности сохраняются не полностью.
        Промпты, итоговые ответы и история сессий сохраняются отдельно.</p>
    </fieldset>
  );
}
