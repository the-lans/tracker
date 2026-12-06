import { Fragment } from "react";
import { linkParts, type InlinePart } from "@/lib/agentMarkdown";
import { AgentInline } from "@/components/common/feedback/AgentInline";

const MAX_LINK_LABEL = 80;
const SLACK_LINK = /<((?:https?:\/\/|mailto:)[^>|\s]+)(?:\|([^>]*))?>/gi;

function decodeSlack(text: string): string {
  return text.replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">");
}

function compact(part: InlinePart): InlinePart {
  if (part.kind !== "link" || part.text !== part.href || part.text.length <= MAX_LINK_LABEL) return part;
  return { ...part, text: part.text.slice(0, MAX_LINK_LABEL - 1) + "…" };
}

/** Общие безопасные ссылки; исходный адрес сохраняется независимо от подписи. */
export function LinkifiedText({ text }: { text: string }) {
  const parts: InlinePart[] = [];
  let start = 0;
  for (const match of text.matchAll(SLACK_LINK)) {
    parts.push(...linkParts(decodeSlack(text.slice(start, match.index))));
    const href = decodeSlack(match[1]!);
    const parsed = linkParts(href);
    if (/^mailto:[^\s<>@]+@[^\s<>@]+$/i.test(href)) {
      parts.push({ kind: "link", href, text: decodeSlack(match[2] || href.slice(7)) });
    } else if (parsed.length === 1 && parsed[0]?.kind === "link" && parsed[0].href === href) {
      parts.push({ kind: "link", href, text: decodeSlack(match[2] || href) });
    } else parts.push({ kind: "text", text: match[0] });
    start = match.index + match[0].length;
  }
  parts.push(...linkParts(decodeSlack(text.slice(start))));
  return <>{parts.map((part, index) => <Fragment key={index}>
    {part.kind === "link" ? <AgentInline parts={[compact(part)]} /> : part.text}
  </Fragment>)}</>;
}
