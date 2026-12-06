import { useState } from "react";
import { slackReactionLabel } from "@/lib/slackEmoji";
import type { MessageReaction } from "./MessageReactions";

export function SlackEmoji({ reaction, decorative = false }: { reaction: MessageReaction; decorative?: boolean }) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  if (reaction.image_url && reaction.image_url !== failedUrl) {
    return <img src={reaction.image_url} alt={decorative ? "" : `:${reaction.name}:`} aria-hidden={decorative || undefined} loading="lazy"
      referrerPolicy="no-referrer" className="inline-block size-4 align-text-bottom object-contain"
      onError={() => setFailedUrl(reaction.image_url ?? null)} />;
  }
  return <span aria-hidden={decorative || undefined}>{slackReactionLabel(reaction.emoji_name || reaction.name)}</span>;
}
