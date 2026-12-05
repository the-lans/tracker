import { RotateCcw, SkipForward } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useContinueAfterFailure, useRestartTask } from "@/hooks/useTasks";
import { toastError } from "@/lib/errors";

export function FailureRecoveryButton({ taskId }: { taskId: string }) {
  const restart = useRestartTask(taskId);
  const continueTask = useContinueAfterFailure(taskId);

  function execute(selected: "restart" | "continue") {
    if (selected === "restart") {
      restart.mutate(undefined, {
        onSuccess: () => toast.success("Задача перезапускается с упавшей ноды"),
        onError: toastError("Не удалось перезапустить"),
      });
    } else {
      continueTask.mutate(undefined, {
        onSuccess: () => toast.success("Задача переводится на паузу — можно писать промпты"),
        onError: toastError("Не удалось продолжить после ошибки"),
      });
    }
  }

  return <div role="group" aria-label="Действие после ошибки" className="flex min-w-0 flex-wrap gap-2">
    <Button size="compact" variant="secondary" disabled={restart.isPending || continueTask.isPending}
      className="h-auto min-h-8! whitespace-normal text-left" onClick={() => execute("restart")}>
      <RotateCcw aria-hidden="true" /> Перезапустить с текущей ноды
    </Button>
    <Button size="compact" variant="ghost" disabled={restart.isPending || continueTask.isPending}
      title="Пропустить упавшую ноду и открыть паузу для промптов"
      className="h-auto min-h-8! whitespace-normal text-left" onClick={() => execute("continue")}>
      <SkipForward aria-hidden="true" /> Продолжить дальше
    </Button>
  </div>;
}
