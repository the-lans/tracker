import { useState } from "react";
import { Check } from "lucide-react";
import { toast } from "sonner";
import { StopActionButton } from "@/components/common/actions/StopActionButton";
import { ButtonLabel } from "@/components/common/actions/ButtonLabel";
import { ConfirmDialog } from "@/components/common/dialogs/ConfirmDialog";
import { useCompleteTask, useManualQueue, useStopManualRequest, useStopTask } from "@/hooks/useTasks";
import { toastError } from "@/lib/errors";
import { nextStoppableRequest, stopRequestLabel } from "@/lib/manualRequests";
import { HEADER_BUTTON } from "@/styles/classes";
import { cn } from "@/lib/utils";

type Action = { kind: "stop" } | { kind: "complete" } | { kind: "request"; requestId: string };

/** Остановка выполнения и завершение задачи — разные действия. */
export function TaskStopButton({ taskId, canStopTask, canCompleteTask = canStopTask, paused = false }: {
  taskId: string;
  canStopTask: boolean;
  canCompleteTask?: boolean;
  paused?: boolean;
}) {
  const [confirmation, setConfirmation] = useState<Action | null>(null);
  const stop = useStopTask(taskId);
  const complete = useCompleteTask(taskId);
  const stopRequest = useStopManualRequest(taskId);
  const { data: queue, isSuccess } = useManualQueue(taskId);
  const request = nextStoppableRequest(queue ?? []) ?? queue?.[0] ?? null;
  const ready = canCompleteTask && isSuccess && queue.length === 0 && (paused || !canStopTask);
  const action: Action | null = ready ? { kind: "complete" }
    : canStopTask && !paused ? { kind: "stop" }
      : request ? { kind: "request", requestId: request.id } : null;

  function confirm() {
    if (!confirmation) return;
    if (action?.kind !== confirmation.kind || (confirmation.kind === "request"
      && (action.kind !== "request" || action.requestId !== confirmation.requestId))) {
      setConfirmation(null);
      toast.info("Состояние задачи изменилось. Выберите действие заново.");
      return;
    }
    const options = {
      onSuccess: () => {
        setConfirmation(null);
        toast.success(confirmation.kind === "complete" ? "Задача завершается" : "Выполнение останавливается");
      },
      onError: toastError(confirmation.kind === "complete" ? "Не удалось завершить задачу" : "Не удалось остановить выполнение"),
    };
    if (confirmation.kind === "complete") complete.mutate(undefined, options);
    else if (confirmation.kind === "stop") stop.mutate(undefined, options);
    else stopRequest.mutate(confirmation.requestId, options);
  }

  const pending = stop.isPending || complete.isPending || stopRequest.isPending;
  const completing = confirmation?.kind === "complete";
  return (
    <>
      {action?.kind === "complete" ? (
        <button type="button"
          className={cn(HEADER_BUTTON, "border-success/50 bg-success-tint text-success-text hover:border-success")}
          aria-label="Готово" title="Завершить задачу" disabled={pending}
          onClick={() => setConfirmation(action)}>
          <Check aria-hidden="true" className="size-3.5" /><ButtonLabel>Готово</ButtonLabel>
        </button>
      ) : action && (
        <StopActionButton label={!canStopTask && request ? stopRequestLabel(request) : "Остановить"}
          title="Прервать текущее выполнение" pending={pending} onClick={() => setConfirmation(action)} />
      )}
      <ConfirmDialog open={confirmation !== null} onOpenChange={(open) => !open && setConfirmation(null)}
        title={completing ? "Завершить задачу?" : "Остановить выполнение?"}
        description={completing
          ? "Задача перейдёт в статус «Готово». Автоматический пуш выполняться не будет."
          : "Текущее выполнение будет прервано. Задача не будет завершена."}
        confirmLabel={completing ? "Готово" : "Остановить"}
        danger={!completing} pending={pending} onConfirm={confirm} />
    </>
  );
}
