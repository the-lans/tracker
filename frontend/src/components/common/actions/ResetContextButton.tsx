import { RotateCcw } from "lucide-react";
import { ButtonLabel } from "@/components/common/actions/ButtonLabel";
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
    aria-label="Сбросить контекст" variant={compact ? "outline" : "secondary"}
    size={compact ? "responsive" : undefined}
    className={compact ? "mx-1" : undefined}>
    <RotateCcw aria-hidden="true" />
    <ButtonLabel className="inline short:inline">Сбросить контекст</ButtonLabel>
  </ConfirmActionButton>;
}
