import { useState, type ReactNode } from "react";
import { Button, type ButtonProps } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/common/dialogs/ConfirmDialog";

/**
 * Кнопка действия, которое теряет данные (пересборка, сброс): запрос уходит
 * только после подтверждения в диалоге с описанием последствий.
 */
export function ConfirmActionButton({
  children,
  title,
  description,
  confirmLabel,
  onConfirm,
  pending = false,
  disabled = false,
  variant = "secondary",
  size,
  className,
  "aria-label": ariaLabel,
}: {
  children: ReactNode;
  title: string;
  description: ReactNode;
  confirmLabel: string;
  onConfirm: () => void;
  pending?: boolean;
  disabled?: boolean;
  variant?: ButtonProps["variant"];
} & Pick<ButtonProps, "size" | "className" | "aria-label">) {
  const [open, setOpen] = useState(false);

  return (
    <>
      <Button variant={variant} size={size} className={className} aria-label={ariaLabel}
        title={ariaLabel ?? title} disabled={disabled || pending} onClick={() => setOpen(true)}>
        {children}
      </Button>
      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title={title}
        description={description}
        confirmLabel={confirmLabel}
        pending={pending || disabled}
        onConfirm={() => {
          if (disabled || pending) return;
          setOpen(false);
          onConfirm();
        }}
      />
    </>
  );
}
