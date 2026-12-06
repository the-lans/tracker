import { ResetContextButton } from "@/components/common/actions/ResetContextButton";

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
    <ResetContextButton pending={pending} disabled={disabled} onReset={onReset} />
  </div>;
}
