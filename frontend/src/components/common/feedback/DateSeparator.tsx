import { CalendarDays } from "lucide-react";
import { FeedNotice } from "@/components/common/feedback/FeedNotice";
import { cn, formatFeedDate } from "@/lib/utils";

/** Раздел 15.2: служебная строка ленты — с этой даты идут следующие реплики. */
export function DateSeparator({ at, className }: { at: number; className?: string }) {
  return (
    <FeedNotice icon={CalendarDays} role="separator" className={cn("font-bold", className)}>
      <time dateTime={new Date(at).toISOString()}>{formatFeedDate(at)}</time>
    </FeedNotice>
  );
}
