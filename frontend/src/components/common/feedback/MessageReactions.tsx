import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { slackReactionLabel } from "@/lib/slackEmoji";

export interface MessageReaction {
  name: string;
  count: number;
  image_url?: string | null;
  emoji_name?: string | null;
}

function ReactionIcon({ reaction }: { reaction: MessageReaction }) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  if (reaction.image_url && reaction.image_url !== failedUrl) {
    return <img src={reaction.image_url} alt="" aria-hidden="true" loading="lazy"
      referrerPolicy="no-referrer" className="size-4 object-contain"
      onError={() => setFailedUrl(reaction.image_url ?? null)} />;
  }
  return <span aria-hidden="true">{slackReactionLabel(reaction.emoji_name || reaction.name)}</span>;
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
            <ReactionIcon reaction={reaction} />
            <span aria-hidden="true" className="ml-1 tabular-nums">{reaction.count}</span>
          </Badge>
        </li>
      ))}
    </ul>
  );
}
