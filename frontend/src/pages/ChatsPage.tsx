import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Hash, MessageCircle, MessagesSquare, Save, Send, Sparkles, Plus, MessageSquarePlus, Check, X } from "lucide-react";
import { FullscreenButton } from "@/components/common/actions/FullscreenButton";
import { useStickToBottom } from "@/hooks/useStickToBottom";
import { ScrollToBottomButton } from "@/components/common/navigation/ScrollToBottomButton";
import { PageHeader } from "@/components/layout/PageHeader";
import { Button } from "@/components/ui/button";
import { ImageAttachment } from "@/components/common/media/ImagePreview";
import { previewKindOf, canOpenInNewTab } from "@/lib/artifactPreview";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { ResizableTextarea, TEXTAREA_MIN_HEIGHT } from "@/components/common/inputs/ResizableTextarea";
import { MentionTextarea } from "@/components/common/inputs/MentionTextarea";
import type { MentionUser } from "@/lib/mentionEditor";
import { SearchInput } from "@/components/common/inputs/SearchInput";
import { UserAvatar } from "@/components/common/avatar/UserAvatar";
import { Badge } from "@/components/ui/badge";
import { MessageText, type MessageTextPart } from "@/components/common/feedback/MessageText";
import { MessageReactions, type MessageReaction } from "@/components/common/feedback/MessageReactions";
import { EmptyState } from "@/components/common/feedback/EmptyState";
import { cn } from "@/lib/utils";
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
  slack_thread_ts: string | null;
  generation_status: string;
  generation_error: string | null;
  generation_next_attempt_at: string | null;
  delivery_status: string | null;
  delivery_error: string | null;
  repository_versions: { repository_id: string; name: string; commit: string }[];
}
interface Attachment { id: string; name: string; path: string; status: string; error?: string }
interface Message { id: string; author: string; author_name?: string | null; author_avatar_url?: string | null; content: string; content_parts?: MessageTextPart[]; attachments: Attachment[]; deleted: boolean; reactions?: MessageReaction[] }
interface OutputFile { path: string; name: string }
const ACTIVE = ["queued", "running", "awaiting_limit"];
const textareaClass = "min-h-28 w-full rounded-md border border-border bg-surface p-3 text-text disabled:opacity-60";

function ChatMessageFeed({ chatId, fullscreen, fixedComposer, messages, children }: {
  chatId: string;
  fullscreen: boolean;
  messages: Message[] | undefined;
  fixedComposer: boolean;
  children: (resizePosition: "top" | "bottom") => React.ReactNode;
}) {
  const { ref, contentRef, onScroll, following, awayFromBottom, hasUnseen, scrollToBottom, refreshPosition } = useStickToBottom<HTMLDivElement>(messages);
  useLayoutEffect(refreshPosition, [fullscreen, refreshPosition]);
  const showJump = awayFromBottom || hasUnseen;
  const composer = children(fixedComposer || (fullscreen && following) ? "top" : "bottom");
  return (
    <div className={cn("flex min-h-0 min-w-0 flex-col", fullscreen ? "flex-1" : "gap-4")}>
      <div className="relative flex min-h-0 flex-1 flex-col">
        <div ref={ref} onScroll={onScroll} role="region" aria-label="История сообщений"
          tabIndex={0} className={cn("overflow-y-auto overscroll-contain [overflow-anchor:none]",
            fullscreen ? "min-h-0 flex-1" : "max-h-[70dvh] min-h-24 pr-1 lg:max-h-[50dvh] lg:pr-2")}>
          <div ref={contentRef} className={cn(fullscreen && "flex min-h-full flex-col")}>
            <div className={cn("divide-y divide-border", fullscreen && "grow shrink-0 px-3 py-3 lg:px-5")}>
              {messages?.length === 0 && <p>Сообщений пока нет</p>}
          {messages?.map((message) => (
            <div key={message.id} className="min-w-0 py-3 first:pt-0">
              <div className="mb-2 flex min-w-0 items-center gap-2.5">
                <UserAvatar name={message.author_name || message.author} imageUrl={message.author_avatar_url} />
                <span className="min-w-0 break-words text-small font-semibold text-text-2">{message.author_name || message.author}</span>
              </div>
              <MessageText content={message.content} parts={message.content_parts} />
              {message.attachments?.map((file) => {
                const url = `/api/chats/${chatId}/files?path=${encodeURIComponent(file.path)}`;
                if (file.status === "available" && previewKindOf(file.path) === "image" && canOpenInNewTab(file.path)) {
                  return <ImageAttachment key={file.id} name={file.name} downloadUrl={url} previewUrl={`${url}&preview=true`} />;
                }
                return <p key={file.id} className="break-all">
                  {file.path ? <a className="text-accent underline" href={url} download>{file.name}</a> : file.name}
                  {file.status !== "available" && <span role="status" className="ml-2 inline-flex max-w-full align-middle">
                    <Badge tone="warning" className="whitespace-normal text-left">Вложение недоступно · {file.error ?? "Ошибка загрузки"}</Badge>
                  </span>}
                </p>;
              })}
              {!message.deleted && <MessageReactions reactions={message.reactions} />}
            </div>
          ))}
            </div>
            {fullscreen && <div className="relative shrink-0 bg-surface lg:sticky lg:bottom-0">
              {showJump && <ScrollToBottomButton hasUnseen={hasUnseen} onClick={scrollToBottom}
                className="fixed lg:absolute lg:bottom-full lg:mb-3" />}
              {composer}
            </div>}
          </div>
        </div>
        {!fullscreen && showJump && <ScrollToBottomButton hasUnseen={hasUnseen} onClick={scrollToBottom} />}
      </div>
      {!fullscreen && composer}
    </div>
  );
}

function ChatDetail({ chatId }: { chatId: string }) {
  const queryClient = useQueryClient();
  const [fullscreen, setFullscreen] = useState(false);
  const desktop = useMediaQuery("(min-width: 1024px)");
  const [composerHeight, setComposerHeight] = useState(TEXTAREA_MIN_HEIGHT);
  const syncComposerHeight = fullscreen && desktop;
  useEffect(() => {
    if (!fullscreen) return;
    function closeOnEscape(event: KeyboardEvent) {
      // Открытое окно картинки сначала обрабатывает Escape самостоятельно.
      if (event.key === "Escape" && !event.defaultPrevented && !document.querySelector('[role="dialog"]')) {
        setFullscreen(false);
      }
    }
    document.addEventListener("keydown", closeOnEscape);
    return () => document.removeEventListener("keydown", closeOnEscape);
  }, [fullscreen]);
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
  const slackProfile = useQuery({
    queryKey: ["profile", "slack"],
    queryFn: () => api.get<{ slack_user_id: string | null }>("/profile/slack"),
    enabled: Boolean(chat.data?.slack_team_id),
  });
  const mentionUsers = useQuery({
    queryKey: ["chat", chatId, "mention-users"],
    queryFn: () => api.get<MentionUser[]>(`/chats/${chatId}/mention-users`),
    enabled: Boolean(chat.data?.slack_team_id),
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
    <Card role="region" aria-label="Переписка" className={cn("flex min-w-0 flex-col gap-4 p-3 lg:p-4",
      fullscreen && "fixed inset-0 z-40 h-dvh gap-0 rounded-none border-0 bg-surface p-0 lg:p-0")}>
      <div className={cn("flex items-center gap-3", fullscreen && "shrink-0 border-b border-border px-3 py-1 lg:px-4")}>
        <h2 className="min-w-0 break-words text-body-lg font-semibold leading-snug" title={chat.data.title}>{chat.data.title}</h2>
        <FullscreenButton fullscreen={fullscreen} onClick={() => setFullscreen((prev) => !prev)} className="size-7 min-h-0! min-w-0!" />
      </div>
      {messages.isError && <p role="alert">Не удалось загрузить сообщения</p>}
      <ChatMessageFeed chatId={chatId} fullscreen={fullscreen} fixedComposer={syncComposerHeight} messages={messages.data}>
      {(resizePosition) => (
      <div className={cn("flex flex-col gap-4", fullscreen && "gap-2 border-t border-border p-3 lg:p-4")}>
      {!chat.data.slack_team_id && <div className="flex flex-col gap-2">
        <Label htmlFor="chat-incoming">Сообщение собеседника</Label>
        <ResizableTextarea resizePosition={resizePosition} resizeLabel="Изменить высоту сообщения собеседника" id="chat-incoming" value={incoming} onChange={(event) => setIncoming(event.target.value)} className={textareaClass} />
        <Button className="self-start" variant="secondary" disabled={!incoming.trim() || addMessage.isPending} onClick={() => addMessage.mutate()}><MessageSquarePlus aria-hidden="true" /> Добавить сообщение</Button>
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
      <div className={cn("grid gap-4", fullscreen && "gap-3 lg:grid-cols-2")}>
      <div className="flex min-w-0 flex-col gap-2">
      <Label htmlFor="chat-prompt">Промт для ответа</Label>
      <ResizableTextarea resizePosition={resizePosition} height={syncComposerHeight ? composerHeight : undefined} onHeightChange={syncComposerHeight ? setComposerHeight : undefined} resizeLabel="Изменить высоту поля промпта" id="chat-prompt" placeholder="Оставьте пустым, чтобы подготовить ответ по контексту переписки" value={prompt} onChange={(event) => setPrompt(event.target.value)} disabled={busy} className={cn(textareaClass, fullscreen && "min-h-16")} />
      <Button size={desktop ? "default" : "compact"} className={cn("self-start", !desktop && "pr-3")} disabled={busy} onClick={() => generate.mutate()}>
        <Sparkles aria-hidden="true" /> Сформировать ответ
      </Button>
      {active && <p role="status">{chat.data.generation_status === "awaiting_limit" ? "Ожидание лимита LLM" : "Ответ формируется…"}</p>}
      {chat.data.generation_status === "failed" && <p role="alert">{chat.data.generation_error ?? "Ошибка генерации"}</p>}
      </div>
      <div className="flex min-w-0 flex-col gap-2">
      <Label htmlFor="chat-draft">Черновик ответа</Label>
      <MentionTextarea ownUserId={slackProfile.data?.slack_user_id ?? undefined} users={mentionUsers.data ?? []} resizePosition={resizePosition} height={syncComposerHeight ? composerHeight : undefined} onHeightChange={syncComposerHeight ? setComposerHeight : undefined} resizeLabel="Изменить высоту поля черновика" id="chat-draft" value={draft} onValueChange={(value) => { setDraft(value); setDirty(true); }} disabled={busy} className={cn(textareaClass, fullscreen && "min-h-16")} />
      {uncertain && <Card role="alert">
        <p>Результат предыдущей отправки неизвестен. Проверьте переписку в Slack и укажите результат.</p>
        <div className="mt-3 flex flex-wrap gap-2">
          <Button variant="secondary" disabled={resolve.isPending} onClick={() => resolve.mutate(true)}><Check aria-hidden="true" /> Сообщение отправлено</Button>
          <Button variant="secondary" disabled={resolve.isPending} onClick={() => resolve.mutate(false)}><X aria-hidden="true" /> Сообщение не отправлено</Button>
        </div>
      </Card>}
      {chat.data.delivery_status === "failed" && <p role="alert">{chat.data.delivery_error}</p>}
      <div className={desktop ? "flex flex-wrap gap-2" : "grid grid-cols-2 gap-2"}>
        <Button size={desktop ? "default" : "compact"} variant="secondary"
          aria-label="Сохранить черновик" title="Сохранить черновик"
          disabled={!dirty || busy} onClick={() => save.mutate()}>
          <Save aria-hidden="true" />
          {desktop ? "Сохранить черновик" : "Сохранить"}
        </Button>
        <Button size={desktop ? "default" : "compact"}
          aria-label={chat.data.slack_team_id ? "Отправить в Slack" : "Отправить"}
          title={chat.data.slack_team_id ? "Отправить в Slack" : "Отправить"}
          disabled={!draft.trim() || busy} onClick={() => send.mutate()}>
          <Send aria-hidden="true" />
          {desktop && chat.data.slack_team_id ? "Отправить в Slack" : "Отправить"}
        </Button>
      </div>
      </div>
      </div>
      </div>
      )}
      </ChatMessageFeed>
    </Card>
  );
}

function ChatListGroup({ title, chats, selected, onSelect }: {
  title: string;
  chats: Chat[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <section aria-label={title} className="flex min-w-0 flex-col gap-1">
      <h2 className="flex items-center justify-between px-2 py-2 text-caption font-bold uppercase tracking-wide text-text-3">
        {title}<Badge>{chats.length}</Badge>
      </h2>
      {chats.length === 0 && <p className="px-2 py-2 text-small text-text-3">Нет чатов</p>}
      {chats.map((chat) => {
        const Icon = chat.slack_team_id && chat.slack_thread_ts ? Hash : MessageCircle;
        return (
          <Button key={chat.id} variant="ghost" aria-pressed={selected === chat.id}
            className={cn("h-auto min-h-11 w-full justify-start whitespace-normal px-2 py-3 text-left font-medium",
              selected === chat.id && "bg-accent-tint text-accent hover:bg-accent-tint hover:text-accent")}
            onClick={() => onSelect(chat.id)}>
            <Icon aria-hidden="true" />
            <span className="min-w-0 break-words">{chat.title}</span>
          </Button>
        );
      })}
    </section>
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
  const personal = (chats.data ?? []).filter((chat) => !chat.slack_team_id || !chat.slack_thread_ts);
  const channels = (chats.data ?? []).filter((chat) => chat.slack_team_id && chat.slack_thread_ts);
  return (
    <div className={PAGE_ROOT}>
      <PageHeader title="Чаты" />
      <div className={cn(PAGE_BODY, "px-3 lg:px-8")}>
        <SearchInput id="chat-search" aria-label="Поиск по чатам" placeholder="Название чата или текст сообщения…" value={search}
          onChange={(event) => setSearch(event.target.value)} onClear={() => setSearch("")} />
        <div className="mt-4 grid min-w-0 items-start gap-4 md:grid-cols-[minmax(180px,280px)_minmax(0,1fr)]">
          <Card className="flex min-w-0 flex-col gap-4 p-2">
            {chats.isError && <p role="alert">Не удалось загрузить чаты</p>}
            {chats.isLoading && <p role="status">Загрузка чатов…</p>}
            {!chats.isLoading && !chats.isError && <>
              <ChatListGroup title="Личные" chats={personal} selected={selected} onSelect={setSelected} />
              <div className="border-t border-border pt-2">
                <ChatListGroup title="Каналы" chats={channels} selected={selected} onSelect={setSelected} />
              </div>
            </>}
            <details className="border-t border-border px-2 pt-3 pb-2">
              <summary className="cursor-pointer text-small font-semibold text-text-2">Новый локальный чат</summary>
              <div className="mt-3 flex flex-col gap-2">
                <Label htmlFor="chat-title">Название чата</Label>
                <Input id="chat-title" value={title} onChange={(event) => setTitle(event.target.value)} />
                <Button variant="secondary" disabled={!title.trim() || create.isPending} onClick={() => create.mutate()}><Plus aria-hidden="true" /> Создать чат</Button>
              </div>
            </details>
          </Card>
          {selected ? <ChatDetail key={selected} chatId={selected} /> : <Card>
            <EmptyState icon={MessagesSquare} title="Выберите чат"
              hint="Выберите личную переписку или обсуждение в канале из списка." />
          </Card>}
        </div>
      </div>
    </div>
  );
}
