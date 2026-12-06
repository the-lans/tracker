import { Fragment } from "react";
import { parseMarkdown } from "@/lib/agentMarkdown";
import { MarkdownTable } from "./MarkdownTable";
import { FormattedInlineText } from "./FormattedInlineText";
import { AgentInline } from "./AgentInline";
import type { MessageReaction } from "./MessageReactions";

export function SlackMessageTable({ text, emoji }: { text: string; emoji?: MessageReaction[] }) {
  const table = parseMarkdown(text).find(block => block.kind === "table");
  if (!table || table.kind !== "table") return <p>{text}</p>;
  return <MarkdownTable {...table} renderCell={parts => parts.map((part, i) => <Fragment key={i}>
    {part.kind === "code" || part.kind === "link" ? <AgentInline parts={[part]} /> : <FormattedInlineText text={part.text} emoji={emoji} />}
  </Fragment>)} />;
}
