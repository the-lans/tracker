export interface MessageTextPart {
  text: string;
  user_id?: string | null;
  is_self?: boolean;
}

/** Разрезаем размеченные части по смещениям, не теряя упоминания вокруг кода. */
export function sliceMessageParts(parts: MessageTextPart[], start: number, end: number): MessageTextPart[] {
  let offset = 0;
  return parts.flatMap(part => {
    const from = Math.max(0, start - offset);
    const to = Math.min(part.text.length, end - offset);
    offset += part.text.length;
    return to > from ? [{ ...part, text: part.text.slice(from, to) }] : [];
  });
}
