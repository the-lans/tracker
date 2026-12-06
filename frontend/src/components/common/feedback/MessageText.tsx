import { Fragment } from "react";
import { CodeBlock } from "@/components/common/feedback/CodeBlock";
import { LinkifiedText } from "@/components/common/feedback/LinkifiedText";
import { cn } from "@/lib/utils";

export interface MessageTextPart {
  text: string;
  user_id?: string | null;
  is_self?: boolean;
}

/** Разрезаем размеченные части по смещениям, не теряя упоминания вокруг кода. */
function sliceParts(parts: MessageTextPart[], start: number, end: number): MessageTextPart[] {
  let offset = 0;
  return parts.flatMap(part => {
    const from = Math.max(0, start - offset);
    const to = Math.min(part.text.length, end - offset);
    offset += part.text.length;
    return to > from ? [{ ...part, text: part.text.slice(from, to) }] : [];
  });
}

function InlineText({ parts, editing }: { parts: MessageTextPart[]; editing: boolean }) {
  return <>{parts.map((part, index) => part.user_id ? (
    <span key={index} title={part.is_self ? "Упоминание вас" : undefined}
      className={cn("rounded", !editing && "px-0.5 py-px", part.is_self
        ? "bg-warning-tint text-warning-text" : "bg-info-tint text-info-text")}>
      {part.text}
    </span>
  ) : <Fragment key={index}>{editing ? part.text : <LinkifiedText text={part.text} />}</Fragment>)}</>;
}

/** Slack-разметка без HTML: код не превращается в ссылки или упоминания. */
export function MessageText({ content, parts, editing = false }: { content: string; parts?: MessageTextPart[]; editing?: boolean }) {
  const source = parts?.length ? parts : [{ text: content }];
  const text = source.map(part => part.text).join("");
  const blocks: React.ReactNode[] = [];
  let start = 0;
  if (!editing) {
    for (const match of text.matchAll(/```([\s\S]*?)(?:```|$)/g)) {
      if (match.index > start) blocks.push(<p key={`text-${start}`} className="whitespace-pre-wrap"><InlineText parts={sliceParts(source, start, match.index)} editing={false} /></p>);
      blocks.push(<CodeBlock key={`code-${match.index}`} code={match[1]!} />);
      start = match.index + match[0].length;
    }
  }
  if (start < text.length || blocks.length === 0) blocks.push(<p key={`text-${start}`} className="whitespace-pre-wrap"><InlineText parts={sliceParts(source, start, text.length)} editing={editing} /></p>);
  return <div className="flex min-w-0 max-w-full flex-col gap-2 break-words text-sm">{blocks}</div>;
}
