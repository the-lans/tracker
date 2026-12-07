import { forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, type ComponentProps } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ResizableTextarea } from "@/components/common/inputs/ResizableTextarea";
import { FieldOverlay } from "@/components/common/inputs/FieldOverlay";
import { PromptCommandMenu } from "@/components/common/inputs/PromptCommandMenu";
import type { TaskCommand } from "@/hooks/useTaskCommands";
import { api } from "@/lib/apiClient";
import { errorMessage } from "@/lib/errors";

interface PromptVariable { name: string; description: string }

type Props = Omit<ComponentProps<typeof ResizableTextarea>, "value" | "onChange" | "onClear"> & {
  chatId: string; value: string; onValueChange: (value: string) => void;
  floatingExtras?: boolean;
  onSubmit?: () => void;
  variablesOpen: boolean; onVariablesOpenChange: (open: boolean) => void;
};

export interface ChatPromptControls { preview: () => void }

export const ChatPromptInput = forwardRef<ChatPromptControls, Props>(function ChatPromptInput(
  { chatId, value, onValueChange, variablesOpen, onVariablesOpenChange, floatingExtras = false, onSubmit, ...props }, controlsRef,
) {
  const field = useRef<HTMLTextAreaElement>(null);
  const revision = useRef(0);
  const pendingCaret = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (pendingCaret.current !== null) {
      field.current?.focus();
      field.current?.setSelectionRange(pendingCaret.current, pendingCaret.current);
      pendingCaret.current = null;
    }
  }, [value]);
  const [selected, setSelected] = useState(0);
  const [previewText, setPreviewText] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewInput, setPreviewInput] = useState(value);
  const shownPreview = previewInput === value ? previewText : null;
  const shownError = previewInput === value ? previewError : null;
  const showCommands = !variablesOpen && value.trimStart().startsWith("/") && !/\s/.test(value.trimStart());
  const prefix = value.trimStart().slice(1, 65);
  const commands = useQuery({
    queryKey: ["chat", chatId, "commands", prefix],
    queryFn: () => api.get<TaskCommand[]>(`/chats/${chatId}/commands`, { prefix }),
    enabled: showCommands,
  });
  const choices = commands.data ?? [];
  const variableCatalog = useQuery({
    queryKey: ["chat", chatId, "prompt-variables"],
    queryFn: () => api.get<PromptVariable[]>(`/chats/${chatId}/prompt/variables`),
    enabled: variablesOpen,
  });
  useEffect(() => { revision.current++; }, [value, chatId]);
  const preview = useMutation({
    mutationFn: () => api.post<{ rendered_text: string }>(`/chats/${chatId}/prompt/preview`, { text: value }),
  });
  function change(text: string) {
    revision.current++; setPreviewText(null); setPreviewError(null); setSelected(0);
    onValueChange(text);
  }
  function choose(command: TaskCommand) {
    change(`/${command.slash_name} `);
    field.current?.focus();
  }
  function insert(variable: string) {
    const start = field.current?.selectionStart ?? value.length;
    const end = field.current?.selectionEnd ?? start;
    const token = `{{${variable}}}`;
    pendingCaret.current = start + token.length;
    change(value.slice(0, start) + token + value.slice(end));
    onVariablesOpenChange(false);
  }
  useImperativeHandle(controlsRef, () => ({ preview: () => {
    if (preview.isPending) return;
    if (shownPreview !== null) { setPreviewText(null); return; }
    setPreviewInput(value); setPreviewError(null);
    const version = revision.current;
    preview.mutate(undefined, {
      onSuccess: data => { if (version === revision.current) setPreviewText(data.rendered_text); },
      onError: error => { if (version === revision.current) setPreviewError(errorMessage(error, "Не удалось показать подстановку")); },
    });
  } }));
  function extra(content: React.ReactNode) {
    return floatingExtras ? <FieldOverlay anchor={field}>{content}</FieldOverlay> : content;
  }
  return <div className="flex min-w-0 flex-col gap-2">
    {shownError && <p role="alert" className="text-small text-danger-text">{shownError}</p>}
    {shownPreview !== null && !variablesOpen && extra(<div className="max-h-60 overflow-auto whitespace-pre-wrap rounded-md bg-surface-2 p-3 text-small" aria-label="После подстановки">{shownPreview}</div>)}
    {showCommands && extra(<PromptCommandMenu id="chat-command-options" commands={choices} selected={selected}
      loading={commands.isFetching} error={commands.isError} onChoose={choose} />)}
    <ResizableTextarea {...props} ref={field} value={value}
      onClear={() => change("")}
      aria-autocomplete="list" aria-controls={showCommands ? "chat-command-options" : undefined}
      aria-activedescendant={showCommands && choices[selected] ? `chat-command-options-${selected}` : undefined}
      onChange={event => change(event.target.value)} onKeyDown={event => {
        if (event.nativeEvent.isComposing || props.disabled || props.readOnly) return;
        if (onSubmit && event.key === "Enter" && event.ctrlKey && !event.metaKey && !event.altKey) {
          event.preventDefault();
          const { selectionStart: start, selectionEnd: end } = event.currentTarget;
          pendingCaret.current = start + 1;
          change(value.slice(0, start) + "\n" + value.slice(end));
          return;
        }
        if (showCommands && choices.length) {
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault(); setSelected(index => (index + (event.key === "ArrowDown" ? 1 : choices.length - 1)) % choices.length);
            return;
          }
          if (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey)) {
            event.preventDefault();
            if (!event.repeat) choose(choices[selected] ?? choices[0]!);
            return;
          }
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); change(value + " "); return; }
        }
        if (onSubmit && event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey) {
          event.preventDefault();
          if (!event.repeat) onSubmit();
        }
      }} />
    {variablesOpen && extra(<div className="flex flex-wrap gap-2 rounded-md bg-surface-2 p-2 text-small">
      {variableCatalog.isPending && <p role="status">Загрузка переменных…</p>}
      {variableCatalog.isError && <p role="alert">Не удалось загрузить переменные</p>}
      {(variableCatalog.data ?? []).map(variable => <button key={variable.name} title={variable.description} type="button" className="touch-target min-w-0 max-w-full rounded border border-border px-2 py-1 text-left font-mono whitespace-normal [overflow-wrap:anywhere]"
        onClick={() => insert(variable.name)}>{`{{${variable.name}}}`}</button>)}
      <p className="w-full text-text-3">Поля задачи недоступны. Переменные можно использовать и в тексте промпта, и в аргументах команды. Пустые поля подставляются пустой строкой.</p>
    </div>)}
  </div>;
});
