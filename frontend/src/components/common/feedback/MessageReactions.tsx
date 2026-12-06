import { Badge } from "@/components/ui/badge";
import { SlackEmoji } from "./SlackEmoji";

export interface MessageReaction {
  name: string;
  count: number;
  image_url?: string | null;
  emoji_name?: string | null;
}

/** Реакции внешней переписки: только чтение, без кнопок добавления и удаления. */
export function MessageReactions({ reactions }: { reactions?: MessageReaction[] }) {
  const visible = reactions?.filter((reaction) => reaction.count > 0) ?? [];
  if (visible.length === 0) return null;
  return (
    <ul aria-label="Реакции из Slack" className="mt-2 flex flex-wrap gap-1.5">
      {visible.map((reaction) => (
        <li key={reaction.name} className="min-w-0 max-w-full">
          <Badge className="max-w-full whitespace-normal break-all" title={`:${reaction.name}:`} aria-label={`${reaction.name}: ${reaction.count}`}>
            <SlackEmoji decorative reaction={reaction} />
            <span aria-hidden="true" className="ml-1 tabular-nums">{reaction.count}</span>
          </Badge>
        </li>
      ))}
    </ul>
  );
}
