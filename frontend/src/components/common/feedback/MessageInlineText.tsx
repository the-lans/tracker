import { Fragment, type ReactNode } from "react";
import { cn } from "@/lib/utils";
import { sliceMessageParts, type MessageTextPart } from "@/lib/messageTextParts";
import { FormattedInlineText } from "./FormattedInlineText";
import { InlineCode } from "./InlineCode";
import type { MessageReaction } from "./MessageReactions";

export function MessageInlineText({ parts, editing, emoji }: { parts: MessageTextPart[]; editing: boolean; emoji?: MessageReaction[] }) {
  const nodes: ReactNode[] = [];
  const text = parts.map(part => part.text).join("");
  function appendText(start: number, end: number) {
    nodes.push(...sliceMessageParts(parts, start, end).map((part, index) => part.user_id ? (
      <span key={`mention-${start}-${index}`} title={part.is_self ? "Упоминание вас" : undefined}
        className={cn("rounded", !editing && "px-0.5 py-px", part.is_self ? "bg-warning-tint text-warning-text" : "bg-info-tint text-info-text")}>
        {part.text}
      </span>
    ) : <Fragment key={`text-${start}-${index}`}>{editing ? part.text : <FormattedInlineText text={part.text} emoji={emoji} />}</Fragment>));
  }
  let start = 0;
  if (!editing) {
    for (const match of text.matchAll(/`([^`\n]+)`/g)) {
      appendText(start, match.index);
      nodes.push(<InlineCode key={`code-${match.index}`} text={match[1]} />);
      start = match.index + match[0].length;
    }
  }
  appendText(start, text.length);
  return <>{nodes}</>;
}
