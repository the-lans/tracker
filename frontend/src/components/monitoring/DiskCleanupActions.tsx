import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/common/dialogs/ConfirmDialog";
import { api } from "@/lib/apiClient";
import { errorMessage } from "@/lib/errors";
import { formatFileSize } from "@/lib/utils";

type CleanupPreview = { status: string; sessions?: { candidates: number; removed_bytes: number } };

export function DiskCleanupActions() {
  const [confirm, setConfirm] = useState(false);
  const preview = useMutation({
    mutationFn: () => api.post<CleanupPreview>("/monitoring/disk/cleanup?dry_run=true"),
    onError: (error) => toast.error(errorMessage(error, "Не удалось получить план очистки")),
  });
  const cleanup = useMutation({
    mutationFn: () => api.post("/monitoring/disk/cleanup?dry_run=false"),
    onSuccess: () => { setConfirm(false); toast.success("Очистка поставлена в очередь. Результат появится в мониторинге."); },
    onError: (error) => toast.error(errorMessage(error, "Не удалось запустить очистку")),
  });
  return <div className="flex min-w-0 flex-col gap-2">
    <div className="flex flex-wrap gap-2">
      <Button variant="secondary" size="sm" disabled={preview.isPending} onClick={() => preview.mutate()}>Предпросмотр очистки</Button>
      <Button variant="secondary" size="sm" disabled={cleanup.isPending} onClick={() => setConfirm(true)}>Очистить сейчас</Button>
    </div>
    {preview.data && <p className="text-small text-text-3">
      {preview.data.status === "busy" ? "Очистка уже выполняется." : `Технические файлы сессий: ${formatFileSize(preview.data.sessions?.removed_bytes ?? 0)}. Docker-кэш и образы проверяются отдельно при выполнении; их объёмы не складываются с общими слоями.`}
    </p>}
    <ConfirmDialog open={confirm} onOpenChange={setConfirm} title="Запустить очистку диска?"
      description="Будут очищены восстановимый кэш и устаревшие данные по срокам из настроек. Файлы активных сессий и сообщения чатов сохраняются."
      confirmLabel="Очистить" pending={cleanup.isPending} onConfirm={() => cleanup.mutate()} />
  </div>;
}
