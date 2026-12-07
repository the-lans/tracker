import { useId, useLayoutEffect, useRef, useState, type ComponentProps } from "react";
import { FieldOverlay } from "./FieldOverlay";
import { ResizableTextarea } from "./ResizableTextarea";
import { MessageText } from "@/components/common/feedback/MessageText";
import { UserAvatar } from "@/components/common/avatar/UserAvatar";
import { mentionEditor, type MentionUser } from "@/lib/mentionEditor";

type Props = Omit<ComponentProps<typeof ResizableTextarea>, "value" | "onChange" | "onClear"> & {
  floatingSuggestions?: boolean;
  onSubmit?: () => void;
  value: string; onValueChange: (value: string) => void; users: MentionUser[]; ownUserId?: string;
};

export function MentionTextarea({ value, onValueChange, users, ownUserId, floatingSuggestions = false, onSubmit, ...props }: Props) {
  const field = useRef<HTMLTextAreaElement>(null);
  const pendingSelection = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (pendingSelection.current === null) return;
    field.current?.focus();
    field.current?.setSelectionRange(pendingSelection.current, pendingSelection.current);
    pendingSelection.current = null;
  }, [value]);
  const listId = useId();
  const [caret, setCaret] = useState<number | null>(null);
  const [active, setActive] = useState(0);
  const editor = mentionEditor(value, users, ownUserId);
  const match = caret === null ? null : /(?:^|\s)@([^@\n]{0,80})$/.exec(editor.text.slice(0, caret));
  const candidates = match ? users.filter(user => user.name.toLocaleLowerCase().includes(match[1]!.toLocaleLowerCase())).slice(0, 8) : [];
  function choose(user: MentionUser) {
    if (!match || caret === null) return;
    const start = caret - match[1]!.length - 1;
    pendingSelection.current = start + user.name.length + 2;
    onValueChange(editor.replace(start, caret, `<@${user.user_id}> `));
    setCaret(null);
  }
  function suggestions(content: React.ReactNode) {
    return floatingSuggestions ? <FieldOverlay anchor={field}>{content}</FieldOverlay> : content;
  }
  return <div className="relative min-w-0">
    <ResizableTextarea {...props} ref={field} value={editor.text}
      textOverlay={value.includes("<@") ? <MessageText content={editor.text} parts={editor.parts} editing /> : undefined}
      onClear={() => { pendingSelection.current = null; onValueChange(""); setCaret(null); setActive(0); }}
      aria-autocomplete="list" aria-controls={candidates.length ? listId : undefined}
      aria-activedescendant={candidates.length ? `${listId}-${Math.min(active, candidates.length - 1)}` : undefined}
      onChange={event => { onValueChange(editor.edit(event.target.value)); setCaret(event.target.selectionStart); setActive(0); }}
      onClick={event => setCaret(event.currentTarget.selectionStart)}
      onBlur={() => setCaret(null)}
      onKeyDown={event => {
        if (event.nativeEvent.isComposing || props.disabled || props.readOnly) return;
        if (onSubmit && event.key === "Enter" && event.ctrlKey && !event.metaKey && !event.altKey) {
          event.preventDefault();
          const { selectionStart: start, selectionEnd: end } = event.currentTarget;
          pendingSelection.current = start + 1;
          onValueChange(editor.edit(editor.text.slice(0, start) + "\n" + editor.text.slice(end)));
          setCaret(null); setActive(0);
          return;
        }
        if (candidates.length) {
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); setCaret(null); return; }
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault(); setActive(index => (index + (event.key === "ArrowDown" ? 1 : candidates.length - 1)) % candidates.length);
            return;
          }
          if (event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey) {
            event.preventDefault();
            if (!event.repeat) choose(candidates[Math.min(active, candidates.length - 1)]!);
            return;
          }
        }
        if (onSubmit && event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey) {
          event.preventDefault();
          if (!event.repeat) onSubmit();
        }
      }} />
    {candidates.length > 0 && suggestions(<div id={listId} role="listbox" aria-label="Упомянуть пользователя"
      className="mt-1 max-h-40 overflow-y-auto rounded-md border border-border bg-surface p-1 shadow-lg">
      {candidates.map((user, index) => <button key={user.user_id} id={`${listId}-${index}`} type="button" role="option" aria-label={`${user.name} ${user.user_id}`}
        aria-selected={index === Math.min(active, candidates.length - 1)}
        className="flex w-full items-center gap-2 rounded px-2 py-1 text-left text-sm hover:bg-info-tint aria-selected:bg-info-tint"
        onPointerDown={event => event.preventDefault()} onClick={() => choose(user)}>
        <UserAvatar name={user.name} imageUrl={user.avatar_url} className="size-6 text-small" />
        <span className="min-w-0 break-words">{user.name}<span className="ml-2 text-small text-text-3">{user.user_id}</span></span>
      </button>)}
    </div>)}
  </div>;
}
