export interface MentionUser { user_id: string; name: string; avatar_url?: string | null }

/** Wire format remains Slack's <@ID>; only the visible editor uses names. */
export function mentionEditor(value: string, users: MentionUser[], ownUserId?: string) {
  const parts: { text: string; user_id?: string; is_self?: boolean }[] = [];
  const tokens: { start: number; end: number; rawStart: number; rawEnd: number }[] = [];
  let text = "", rawStart = 0;
  for (const match of value.matchAll(/<@([UW][A-Z0-9]+)(?:\|[^>]*)?>/g)) {
    const prefix = value.slice(rawStart, match.index);
    text += prefix;
    if (prefix) parts.push({text: prefix});
    const start = text.length;
    text += `@${users.find(user => user.user_id === match[1])?.name ?? match[1]}`;
    parts.push({text: text.slice(start), user_id: match[1], is_self: match[1] === ownUserId});
    rawStart = match.index + match[0].length;
    tokens.push({ start, end: text.length, rawStart: match.index, rawEnd: rawStart });
  }
  text += value.slice(rawStart);
  if (value.slice(rawStart)) parts.push({text: value.slice(rawStart)});
  function rawOffset(offset: number) {
    let delta = 0;
    for (const token of tokens) {
      if (token.end > offset) break;
      delta += (token.rawEnd - token.rawStart) - (token.end - token.start);
    }
    return offset + delta;
  }
  function replace(start: number, end: number, replacement: string) {
    // Editing inside a name turns that mention into plain text, never a broken ID.
    for (const token of tokens) {
      if (start > token.start && start < token.end) {
        replacement = text.slice(token.start, start) + replacement;
        start = token.start;
      }
      if (end > token.start && end < token.end) {
        replacement += text.slice(end, token.end);
        end = token.end;
      }
    }
    return value.slice(0, rawOffset(start)) + replacement + value.slice(rawOffset(end));
  }
  function edit(next: string) {
    let start = 0, end = text.length, nextEnd = next.length;
    while (start < end && start < nextEnd && text[start] === next[start]) start++;
    while (end > start && nextEnd > start && text[end - 1] === next[nextEnd - 1]) { end--; nextEnd--; }
    return replace(start, end, next.slice(start, nextEnd));
  }
  return { text, parts, edit, replace };
}
