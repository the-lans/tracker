import { useState } from "react";
import { Save } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useUpdatePeriodicTask } from "@/hooks/useAdmin";
import { toastError } from "@/lib/errors";
import type { PeriodicTask } from "@/lib/types";

export function DockerImagePolicy({ task }: { task: PeriodicTask }) {
  const [days, setDays] = useState(String(task.image_retention_days ?? 7));
  const update = useUpdatePeriodicTask(task.id);
  const value = Number(days);
  const valid = Number.isInteger(value) && value >= 1 && value <= 3650;
  return <div className="mt-2 flex flex-col gap-2">
    <div className="flex flex-wrap items-center gap-2">
      <Label htmlFor={`image-days-${task.id}`}>Дней без использования</Label>
      <Input id={`image-days-${task.id}`} type="number" min={1} max={3650}
        className="h-8 w-24" value={days} onChange={(event) => setDays(event.target.value)} />
      <Button size="icon" variant="ghost" aria-label="Сохранить срок хранения образов"
        disabled={!valid || update.isPending || value === task.image_retention_days}
        onClick={() => update.mutate({ image_retention_days: value }, { onError: toastError("Не удалось сохранить срок") })}>
        <Save className="size-4" />
      </Button>
    </div>
    <p className="text-caption text-text-3">Срок считается с последнего использования, а не со сборки. Необходимые образы сохраняются. Дополнительные версии для отката не хранятся.</p>
    {task.last_result && <details className="min-w-0 text-meta">
      <summary className="cursor-pointer">Результат очистки</summary>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all">{task.last_result}</pre>
    </details>}
  </div>;
}
