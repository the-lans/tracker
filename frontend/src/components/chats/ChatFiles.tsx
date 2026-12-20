import { useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Paperclip, X } from "lucide-react";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";

export interface ChatOutputFile { path: string; name: string }
const COMPOSER_ATTACH_BUTTON = "touch-hit size-9 short:size-9 min-h-0! min-w-0! shrink-0 [&_svg]:size-4";
const nameOf = (path: string) => path.split("/").at(-1) ?? path;
function useFilesRefresh(chatId: string) {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: ["chat", chatId] });
    void client.invalidateQueries({ queryKey: ["chats"] });
  };
}

export function ChatUploadButton({ chatId, prompt = false, disabled = false }: {
  chatId: string; prompt?: boolean; disabled?: boolean;
}) {
  const input = useRef<HTMLInputElement>(null);
  const refresh = useFilesRefresh(chatId);
  const label = prompt ? "Прикрепить файл к промпту" : "Загрузить файл в «Файлы ответа»";
  const upload = useMutation({
    mutationKey: ["chat-files", chatId, "upload"],
    mutationFn: async (files: File[]) => {
      for (const file of files) {
        const body = new FormData(); body.append("file", file);
        await api.post(`/chats/${chatId}/files?attach_to_prompt=${prompt}`, body);
      }
    },
    onSettled: refresh,
    onError: toastError("Не удалось загрузить файл"),
  });
  return <>
    <input ref={input} type="file" multiple className="hidden" aria-label={`${label} — выбор файла`} tabIndex={-1}
      onChange={event => {
        const files = Array.from(event.currentTarget.files ?? []);
        if (files.length) upload.mutate(files);
        event.currentTarget.value = "";
      }} />
    <Button type="button" variant="secondary" size="icon" title={label} aria-label={label} disabled={disabled || upload.isPending}
      className={prompt ? COMPOSER_ATTACH_BUTTON : "shrink-0"}
      onClick={() => input.current?.click()}><Paperclip aria-hidden="true" /></Button>
    {upload.isPending && <span role="status" className="text-caption">Загрузка…</span>}
  </>;
}

function useAttachments(chatId: string) {
  const client = useQueryClient();
  const refresh = useFilesRefresh(chatId);
  return useMutation({
    mutationKey: ["chat-files", chatId, "select"],
    mutationFn: (body: { target: "prompt" | "draft"; paths: string[]; remove?: boolean }) =>
      api.post(`/chats/${chatId}/attachments`, body),
    onSuccess: updated => { client.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось изменить вложения"),
  });
}

export function SelectedChatFiles({ chatId, target, paths, disabled }: {
  chatId: string; target: "prompt" | "draft"; paths: string[]; disabled: boolean;
}) {
  const change = useAttachments(chatId);
  if (!paths.length) return null;
  return <ul className="mt-1 flex min-w-0 flex-wrap gap-1" aria-label={target === "prompt" ? "Вложения промпта" : "Вложения черновика"}>
    {paths.map(path => <li key={path} className="inline-flex max-w-full items-center gap-1 rounded border border-border px-2 py-1 text-caption">
      <a className="min-w-0 break-all text-accent" href={`/api/chats/${chatId}/files?path=${encodeURIComponent(path)}`} download>{nameOf(path)}</a>
      <button type="button" className="inline-flex size-7 shrink-0 items-center justify-center" disabled={disabled || change.isPending}
        aria-label={`Убрать ${nameOf(path)} из ${target === "prompt" ? "промпта" : "черновика"}`}
        onClick={() => change.mutate({ target, paths: [path], remove: true })}><X className="size-3" aria-hidden="true" /></button>
    </li>)}
  </ul>;
}

export function DraftAttachButton({ chatId, files, selected, disabled }: {
  chatId: string; files: ChatOutputFile[]; selected: string[]; disabled: boolean;
}) {
  const [open, setOpen] = useState(false);
  const change = useAttachments(chatId);
  return <>
    <Button type="button" variant="secondary" size="icon" aria-label="Прикрепить файлы к черновику" title="Прикрепить файлы к черновику"
      disabled={disabled} onClick={() => setOpen(true)}
      className={COMPOSER_ATTACH_BUTTON}><Paperclip aria-hidden="true" /></Button>
    <Dialog open={open} onOpenChange={setOpen}><DialogContent className="max-h-[85dvh] overflow-y-auto">
      <DialogHeader><DialogTitle>Прикрепить файлы к черновику</DialogTitle></DialogHeader>
      <p className="text-small text-text-3">Выберите внутренние файлы ответа. Они отправятся только после нажатия «Отправить».</p>
      {!files.length && <p>Сначала загрузите или создайте файлы в «Файлы ответа».</p>}
      <div className="mt-3 space-y-2">{files.map(file => <label key={file.path} className="flex min-w-0 items-start gap-2 rounded border border-border p-2 text-small">
        <input type="checkbox" checked={selected.includes(file.path)} disabled={disabled || change.isPending}
          onChange={event => change.mutate({ target: "draft", paths: [file.path], remove: !event.target.checked })} />
        <span className="min-w-0 break-all">{file.name}</span>
      </label>)}</div>
      <DialogFooter><Button onClick={() => setOpen(false)}>Готово</Button></DialogFooter>
    </DialogContent></Dialog>
  </>;
}

export function ChatResponseFiles({ chatId, files, disabled }: { chatId: string; files: ChatOutputFile[]; disabled: boolean }) {
  return <div className="relative min-w-0">
    <div className="absolute right-0 top-0"><ChatUploadButton chatId={chatId} disabled={disabled} /></div>
    <details><summary className="min-h-9 cursor-pointer py-2 pr-12 font-semibold">Файлы ответа{files.length ? ` (${files.length})` : ""}</summary>
      {files.length ? <ul className="mt-1 space-y-1">{files.map(file => <li key={file.path} className="break-all text-small">
        <a className="text-accent underline" href={`/api/chats/${chatId}/files?path=${encodeURIComponent(file.path)}`} download>{file.name}</a>
      </li>)}</ul> : <p className="text-small text-text-3">Файлов пока нет.</p>}
    </details>
  </div>;
}
