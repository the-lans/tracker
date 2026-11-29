import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { PageHeader } from "@/components/layout/PageHeader";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";
import { PAGE_BODY, PAGE_ROOT } from "@/styles/classes";

interface Chat {
  id: string;
  title: string;
  draft: string;
  slack_team_id: string | null;
  generation_status: string;
  generation_error: string | null;
  generation_next_attempt_at: string | null;
  delivery_status: string | null;
  delivery_error: string | null;
  repository_versions: { repository_id: string; name: string; commit: string }[];
}
interface Attachment { id: string; name: string; path: string; status: string; error?: string }
interface Message { id: string; author: string; content: string; attachments: Attachment[]; deleted: boolean }
interface OutputFile { path: string; name: string }
const ACTIVE = ["queued", "running", "awaiting_limit"];
const textareaClass = "min-h-28 w-full rounded-md border border-border bg-surface p-3 text-text disabled:opacity-60";

function ChatDetail({ chatId }: { chatId: string }) {
  const queryClient = useQueryClient();
  const chat = useQuery({
    queryKey: ["chat", chatId],
    queryFn: () => api.get<Chat>(`/chats/${chatId}`),
    refetchInterval: (query) => ACTIVE.includes(query.state.data?.generation_status ?? "") ? 2000 : false,
  });
  const messages = useQuery({
    queryKey: ["chat", chatId, "messages"],
    queryFn: () => api.get<Message[]>(`/chats/${chatId}/messages`),
    refetchInterval: 10000,
  });
  const outputs = useQuery({
    queryKey: ["chat", chatId, "outputs"],
    queryFn: () => api.get<OutputFile[]>(`/chats/${chatId}/outputs`),
    refetchInterval: (query) => ACTIVE.includes(chat.data?.generation_status ?? "") ? 2000 : query.state.error ? false : 10000,
  });
  const [draft, setDraft] = useState("");
  const [dirty, setDirty] = useState(false);
  const [prompt, setPrompt] = useState("");
  const [incoming, setIncoming] = useState("");
  const previousStatus = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!chat.data) return;
    const finished = previousStatus.current !== undefined
      && ACTIVE.includes(previousStatus.current) && !ACTIVE.includes(chat.data.generation_status);
    if (!dirty || finished) {
      setDraft(chat.data.draft);
      if (finished) setDirty(false);
    }
    previousStatus.current = chat.data.generation_status;
  }, [chat.data, dirty]);
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["chat", chatId] });
    void queryClient.invalidateQueries({ queryKey: ["chats"] });
  };
  const save = useMutation({
    mutationFn: () => api.put<Chat>(`/chats/${chatId}/draft`, { draft }),
    onSuccess: (updated) => { setDirty(false); queryClient.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось сохранить черновик"),
  });
  const generate = useMutation({
    mutationFn: async () => {
      if (dirty) await api.put(`/chats/${chatId}/draft`, { draft });
      return api.post<Chat>(`/chats/${chatId}/generate`, { prompt });
    },
    onSuccess: (updated) => { setDirty(false); queryClient.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось начать генерацию"),
  });
  const send = useMutation({
    mutationFn: async () => {
      if (dirty) await api.put(`/chats/${chatId}/draft`, { draft });
      return api.post<Message>(`/chats/${chatId}/send`);
    },
    onSuccess: () => { setDraft(""); setDirty(false); refresh(); },
    onError: (error) => { toastError("Не удалось отправить сообщение")(error); refresh(); },
  });
  const resolve = useMutation({
    mutationFn: (wasSent: boolean) => api.post<Chat>(`/chats/${chatId}/delivery/resolve`, { was_sent: wasSent }),
    onSuccess: (updated) => { setDraft(updated.draft); setDirty(false); refresh(); },
    onError: toastError("Не удалось сохранить решение"),
  });
  const addMessage = useMutation({
    mutationFn: () => api.post<Message>(`/chats/${chatId}/messages`, { author: "Собеседник", content: incoming }),
    onSuccess: () => { setIncoming(""); refresh(); },
    onError: toastError("Не удалось добавить сообщение"),
  });
  if (chat.isError) return <p role="alert">Не удалось загрузить чат</p>;
  if (!chat.data) return <p role="status">Загрузка чата…</p>;
  const active = ACTIVE.includes(chat.data.generation_status);
  const uncertain = ["sending", "unknown"].includes(chat.data.delivery_status ?? "");
  const busy = active || uncertain || save.isPending || generate.isPending || send.isPending;
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <h2 className="break-words text-lg font-bold">{chat.data.title}</h2>
      {messages.isError && <p role="alert">Не удалось загрузить сообщения</p>}
      {messages.data?.length === 0 && <p>Сообщений пока нет</p>}
      {messages.data?.map((message) => (
        <Card key={message.id} className="min-w-0">
          <strong>{message.author}</strong>
          <p className="whitespace-pre-wrap break-words">{message.content}</p>
          {message.attachments?.map((file) => file.status === "available" ? (
            <p key={file.id} className="break-all"><a className="text-accent underline" href={`/api/chats/${chatId}/files?path=${encodeURIComponent(file.path)}`} download>{file.name}</a></p>
          ) : <p key={file.id} role="status">{file.name}: вложение недоступно ({file.error ?? "ошибка загрузки"})</p>)}
        </Card>
      ))}
      {!chat.data.slack_team_id && <div className="flex flex-col gap-2">
        <Label htmlFor="chat-incoming">Сообщение собеседника</Label>
        <textarea id="chat-incoming" value={incoming} onChange={(event) => setIncoming(event.target.value)} className={textareaClass} />
        <Button className="self-start" variant="secondary" disabled={!incoming.trim() || addMessage.isPending} onClick={() => addMessage.mutate()}>Добавить сообщение</Button>
      </div>}
      {chat.data.repository_versions.length > 0 && (
        <details><summary>Версии кода для последнего ответа</summary>
          {chat.data.repository_versions.map((repo) => <p key={repo.repository_id} className="break-all">{repo.name}: {repo.commit}</p>)}
        </details>
      )}
      {outputs.isError && <p role="alert">Не удалось загрузить файлы ответа</p>}
      {!!outputs.data?.length && <div>
        <h3 className="font-semibold">Файлы ответа</h3>
        {outputs.data.map((file) => <p key={file.path} className="break-all"><a className="text-accent underline" href={`/api/chats/${chatId}/files?path=${encodeURIComponent(file.path)}`} download>{file.name}</a></p>)}
      </div>}
      <Label htmlFor="chat-prompt">Промт для ответа</Label>
      <textarea id="chat-prompt" value={prompt} onChange={(event) => setPrompt(event.target.value)} disabled={busy} className={textareaClass} />
      <Button className="self-start" disabled={!prompt.trim() || busy} onClick={() => generate.mutate()}>Сформировать ответ</Button>
      {active && <p role="status">{chat.data.generation_status === "awaiting_limit" ? "Ожидание лимита LLM" : "Ответ формируется…"}</p>}
      {chat.data.generation_status === "failed" && <p role="alert">{chat.data.generation_error ?? "Ошибка генерации"}</p>}
      <Label htmlFor="chat-draft">Черновик ответа</Label>
      <textarea id="chat-draft" value={draft} onChange={(event) => { setDraft(event.target.value); setDirty(true); }} disabled={busy} className={textareaClass} />
      {uncertain && <Card role="alert">
        <p>Результат предыдущей отправки неизвестен. Проверьте переписку в Slack и укажите результат.</p>
        <div className="mt-3 flex flex-wrap gap-2">
          <Button variant="secondary" disabled={resolve.isPending} onClick={() => resolve.mutate(true)}>Сообщение отправлено</Button>
          <Button variant="secondary" disabled={resolve.isPending} onClick={() => resolve.mutate(false)}>Сообщение не отправлено</Button>
        </div>
      </Card>}
      {chat.data.delivery_status === "failed" && <p role="alert">{chat.data.delivery_error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" disabled={!dirty || busy} onClick={() => save.mutate()}>Сохранить черновик</Button>
        <Button disabled={!draft.trim() || busy} onClick={() => send.mutate()}>{chat.data.slack_team_id ? "Отправить в Slack" : "Отправить"}</Button>
      </div>
    </div>
  );
}

export function ChatsPage() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [title, setTitle] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const chats = useQuery({
    queryKey: ["chats", search], queryFn: () => api.get<Chat[]>("/chats", { search }), refetchInterval: 10000,
  });
  const create = useMutation({
    mutationFn: () => api.post<Chat>("/chats", { title }),
    onSuccess: (chat) => { setTitle(""); setSearch(""); setSelected(chat.id); void queryClient.invalidateQueries({ queryKey: ["chats"] }); },
    onError: toastError("Не удалось создать чат"),
  });
  return (
    <div className={PAGE_ROOT}>
      <PageHeader title="Чаты" />
      <div className={PAGE_BODY}>
        <Label htmlFor="chat-search">Поиск по чатам</Label>
        <Input id="chat-search" value={search} onChange={(event) => setSearch(event.target.value)} />
        <div className="mt-4 grid min-w-0 gap-4 md:grid-cols-[minmax(180px,260px)_minmax(0,1fr)]">
          <div className="flex min-w-0 flex-col gap-2">
            <Label htmlFor="chat-title">Новый локальный чат</Label>
            <Input id="chat-title" value={title} onChange={(event) => setTitle(event.target.value)} />
            <Button variant="secondary" disabled={!title.trim() || create.isPending} onClick={() => create.mutate()}>Создать чат</Button>
            {chats.isError && <p role="alert">Не удалось загрузить чаты</p>}
            {chats.isLoading && <p role="status">Загрузка чатов…</p>}
            {chats.data?.length === 0 && <p>Чатов пока нет</p>}
            {chats.data?.map((chat) => <Button key={chat.id} variant="secondary" className="h-auto min-h-11 whitespace-normal break-words" onClick={() => setSelected(chat.id)}>{chat.title}</Button>)}
          </div>
          {selected ? <ChatDetail key={selected} chatId={selected} /> : <p>Выберите чат</p>}
        </div>
      </div>
    </div>
  );
}
