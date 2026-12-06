import { InlineCode } from "./InlineCode";
import { Fragment } from "react";
import { SlackEmoji } from "./SlackEmoji";
import { LinkifiedText } from "./LinkifiedText";
import type { MessageReaction } from "./MessageReactions";

/** Код и адреса ссылок не подвергаются преобразованию emoji. */
export function FormattedInlineText({ text, emoji = [] }: { text: string; emoji?: MessageReaction[] }) {
  const catalog = new Map(emoji.map(item => [item.name, item]));
  return <>{text.split(/(`[^`\n]+`|<https?:\/\/[^>]+>|https?:\/\/[^\s<>]+)/g).map((part, i) => part.startsWith("`") && part.endsWith("`")
    ? <InlineCode key={i} text={part.slice(1, -1)} />
    : /^(?:<)?https?:\/\//.test(part) ? <LinkifiedText key={i} text={part} />
    : <Fragment key={i}>{part.split(/(:[a-zA-Z0-9_+-]+:(?::skin-tone-[2-6]:){0,2})/g).map((piece, index) => /^:[a-zA-Z0-9_+-]+:(?::skin-tone-[2-6]:){0,2}$/.test(piece)
      ? <SlackEmoji key={index} reaction={catalog.get(piece.slice(1, -1)) ?? {name: piece.slice(1, -1), count: 0}} />
      : <LinkifiedText key={index} text={piece} />)}</Fragment>)}</>;
}
