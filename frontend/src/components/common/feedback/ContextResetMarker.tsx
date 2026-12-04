import { RotateCcw } from "lucide-react";
import { ConfirmActionButton } from "@/components/common/actions/ConfirmActionButton";

/** Отметка сброса контекста и действие повторного сброса внутри переписки. */
export function ContextResetMarker({ timestamp, pending, disabled, onReset }: {
  timestamp?: string | null;
  pending: boolean;
  disabled: boolean;
  onReset: () => void;
}) {
  return <div data-context-start role="group" aria-label="Контекст переписки" className="flex min-w-0 flex-wrap items-center justify-center gap-2 py-3">
    {timestamp && <span role="status" className="min-w-0 text-small text-text-3">
      Контекст с {new Date(timestamp).toLocaleDateString("ru-RU", { timeZone: "Europe/Moscow" })}
    </span>}
    <ConfirmActionButton title="Сбросить контекст переписки?"
      description="Модель начнёт новую сессию с начала текущего дня «Дейли». Начало дня берётся из настроек Tracker по московскому времени. Более ранняя переписка не войдёт в контекст. История переписки и черновик сохранятся. Отменить сброс нельзя."
      confirmLabel="Начать заново" pending={pending} disabled={disabled} onConfirm={onReset}>
      <RotateCcw aria-hidden="true" /> Сбросить контекст
    </ConfirmActionButton>
  </div>;
}
