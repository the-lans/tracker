import { RotateCcw } from "lucide-react";
import { ConfirmActionButton } from "@/components/common/actions/ConfirmActionButton";

/** Единое подтверждение сброса для отметки в истории и компактной кнопки заголовка. */
export function ResetContextButton({ pending, disabled, onReset, compact = false }: {
  pending: boolean;
  disabled: boolean;
  onReset: () => void;
  compact?: boolean;
}) {
  return <ConfirmActionButton title="Сбросить контекст переписки?"
    description="Модель начнёт новую сессию с начала текущего дня «Дейли». Начало дня берётся из настроек Tracker по московскому времени. Более ранняя переписка не войдёт в контекст. История переписки и черновик сохранятся. Отменить сброс нельзя."
    confirmLabel="Начать заново" pending={pending} disabled={disabled} onConfirm={onReset}
    aria-label="Сбросить контекст" variant={compact ? "ghost" : "secondary"}
    size={compact ? "compact" : undefined}
    className={compact ? "touch-hit mx-1 size-7 min-h-0! min-w-0! shrink-0 p-0 lg:w-auto lg:px-2 [&_svg]:size-3.5" : undefined}>
    <RotateCcw aria-hidden="true" />
    <span className={compact ? "hidden lg:inline" : undefined}>Сбросить контекст</span>
  </ConfirmActionButton>;
}
