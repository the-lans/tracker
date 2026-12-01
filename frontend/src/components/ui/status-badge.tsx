import { Badge, type BadgeProps } from "@/components/ui/badge";

interface StatusBadgeProps extends Omit<BadgeProps, "children" | "tone"> {
  status: string;
  labels: Readonly<Record<string, string>>;
  tones: Readonly<Record<string, BadgeProps["tone"]>>;
}

/** Общий вид статусов; подписи и семантические цвета задаются в lib/labels. */
export function StatusBadge({ status, labels, tones, ...props }: StatusBadgeProps) {
  return <Badge tone={tones[status] ?? "neutral"} {...props}>{labels[status] ?? status}</Badge>;
}
