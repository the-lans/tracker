import { useState } from "react";
import { RotateCcw, SkipForward } from "lucide-react";
import { toast } from "sonner";
import { SplitActionButton, type SplitAction } from "@/components/common/actions/SplitActionButton";
import { useContinueAfterFailure, useRestartTask } from "@/hooks/useTasks";
import { toastError } from "@/lib/errors";

type RecoveryAction = "restart" | "continue";
const ACTIONS: readonly SplitAction<RecoveryAction>[] = [
  { value: "restart", label: "Перезапустить с текущей ноды", title: "Повторить выполнение упавшей ноды", icon: <RotateCcw /> },
  { value: "continue", label: "Продолжить дальше", title: "Пропустить упавшую ноду и открыть паузу для промптов", icon: <SkipForward /> },
];

export function FailureRecoveryButton({ taskId }: { taskId: string }) {
  const [action, setAction] = useState<RecoveryAction>("restart");
  const restart = useRestartTask(taskId);
  const continueTask = useContinueAfterFailure(taskId);

  function execute(selected: RecoveryAction) {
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

  return <SplitActionButton actions={ACTIONS} value={action} onValueChange={setAction} onAction={execute}
    iconOnlyOnMobile label="Действие после ошибки" menuLabel="Выбрать действие после ошибки"
    disabled={restart.isPending || continueTask.isPending}
    className="text-body text-text-2 hover:border-accent hover:bg-accent-tint hover:text-accent focus-within:border-accent" />;
}
