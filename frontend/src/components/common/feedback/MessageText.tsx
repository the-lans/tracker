import { sliceMessageParts, type MessageTextPart } from "@/lib/messageTextParts";
export type { MessageTextPart } from "@/lib/messageTextParts";
import { MessageInlineText } from "./MessageInlineText";
import type { MessageReaction } from "./MessageReactions";
import { SlackMessageTable } from "./SlackMessageTable";
import { CodeBlock } from "@/components/common/feedback/CodeBlock";

/** Slack-разметка без HTML: код не превращается в ссылки или упоминания. */
export function MessageText({ content, parts, emoji, editing = false }: { content: string; parts?: MessageTextPart[]; emoji?: MessageReaction[]; editing?: boolean }) {
  const source = parts?.length ? parts : [{ text: content }];
  if (editing) return <MessageInlineText parts={source} editing emoji={emoji} />;
  const text = source.map(part => part.text).join("");
  const blocks: React.ReactNode[] = [];
  let start = 0;
  if (!editing) {
    for (const match of text.matchAll(/```([\s\S]*?)(?:```|(?![\s\S]))|(^\|[^\n]*\|\n\|[ \-:|]+\|(?:\n\|[^\n]*\|)*)/gm)) {
      if (match.index > start) blocks.push(<p key={`text-${start}`} className="whitespace-pre-wrap"><MessageInlineText parts={sliceMessageParts(source, start, match.index)} editing={false} emoji={emoji} /></p>);
      blocks.push(match[2] ? <div key={`table-${match.index}`} className="min-w-0 max-w-full overflow-x-auto"><SlackMessageTable text={match[2]} emoji={emoji} /></div> : <CodeBlock key={`code-${match.index}`} code={match[1]!} />);
      start = match.index + match[0].length;
    }
  }
  if (start < text.length || blocks.length === 0) blocks.push(<p key={`text-${start}`} className="whitespace-pre-wrap"><MessageInlineText parts={sliceMessageParts(source, start, text.length)} editing={editing} emoji={emoji} /></p>);
  return <div className="flex min-w-0 max-w-full flex-col gap-2 break-words text-sm">{blocks}</div>;
}
