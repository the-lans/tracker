import { Eye, EyeOff } from "lucide-react";
import { Button, type ButtonProps } from "@/components/ui/button";

/** Иконка показывает текущую видимость; нажатие переключает состояние. */
export function VisibilityButton({ isHidden, label, ...props }: Omit<ButtonProps, "children"> & {
  isHidden: boolean; label: string;
}) {
  const Icon = isHidden ? EyeOff : Eye;
  return <Button variant="ghost" size="icon" {...props} aria-label={label} title={label}>
    <Icon aria-hidden="true" />
  </Button>;
}
