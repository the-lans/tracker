import { ChatUploadButton, DraftAttachButton, SelectedChatFiles, ChatResponseFiles } from "@/components/chats/ChatFiles";
import { useChatUnreadNotification } from "@/hooks/useChatUnreadNotification";
import { ConfirmDialog } from "@/components/common/dialogs/ConfirmDialog";
import { StopActionButton } from "@/components/common/actions/StopActionButton";
import { ChatAutosaveIndicator } from "@/components/chats/ChatAutosaveIndicator";
import { continuesMessageGroup } from "@/lib/messageGrouping";
import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient, useIsMutating } from "@tanstack/react-query";
import { ArrowLeft, Braces, Eye, Hash, MessageCircle, MessagesSquare, Save, Send, Sparkles, Plus, MessageSquarePlus, Check, X } from "lucide-react";
import { ChatPromptInput, type ChatPromptControls } from "@/components/chats/ChatPromptInput";
import { CollapsibleSection } from "@/components/common/feedback/CollapsibleSection";
import { ChatActivityHistory } from "@/components/chats/ChatActivityHistory";
import { ChatActivity } from "@/components/chats/ChatActivity";
import { LocalDiscussion } from "@/components/chats/LocalDiscussion";
import { ChatLlmAccountBadge } from "@/components/chats/ChatLlmAccountBadge";
import { ResetContextButton } from "@/components/common/actions/ResetContextButton";
import { ContextResetMarker } from "@/components/common/feedback/ContextResetMarker";
import { VisibilityButton } from "@/components/common/actions/VisibilityButton";
import { Switch } from "@/components/ui/switch";
import { FullscreenButton } from "@/components/common/actions/FullscreenButton";
import { useChatComposer } from "@/hooks/useChatComposer";
import { useChatMessages } from "@/hooks/useChatMessages";
import { useStickToBottom } from "@/hooks/useStickToBottom";
import { ScrollToBottomButton } from "@/components/common/navigation/ScrollToBottomButton";
import { PageHeader } from "@/components/layout/PageHeader";
import { Button } from "@/components/ui/button";
import { ImageAttachment } from "@/components/common/media/ImagePreview";
import { previewKindOf, canOpenInNewTab } from "@/lib/artifactPreview";
import { useAvailableViewportHeight } from "@/hooks/useAvailableViewportHeight";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { ResizableTextarea } from "@/components/common/inputs/ResizableTextarea";
import { MentionTextarea } from "@/components/common/inputs/MentionTextarea";
import { mentionEditor, type MentionUser } from "@/lib/mentionEditor";
import { ExpandableComposer } from "@/components/common/inputs/ExpandableComposer";
import { ComposerPanel } from "@/components/common/inputs/ComposerPanel";
import { FieldActions, FieldActionButton } from "@/components/common/inputs/FieldActions";
import { SearchInput } from "@/components/common/inputs/SearchInput";
import { UserAvatar } from "@/components/common/avatar/UserAvatar";
import { Badge } from "@/components/ui/badge";
import { MessageText, type MessageTextPart } from "@/components/common/feedback/MessageText";
import { MessageReactions, type MessageReaction } from "@/components/common/feedback/MessageReactions";
import { EmptyState } from "@/components/common/feedback/EmptyState";
import { calendarDayKey, cn } from "@/lib/utils";
import { DateSeparator } from "@/components/common/feedback/DateSeparator";
import { MessageTime } from "@/components/common/feedback/MessageTime";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";
import { PAGE_BODY, PAGE_ROOT } from "@/styles/classes";

interface Chat {
  id: string;
  title: string;
  last_message_at?: string | null;
  unread?: boolean;
  unread_at?: string | null;
  response_completed_at?: string | null;
  hidden?: boolean;
  context_started_at?: string | null;
  draft: string;
  prompt_attachments?: string[];
  draft_attachments?: string[];
  reply_prompt?: string;
  llm_account_id?: string | null;
  slack_team_id: string | null;
  slack_thread_ts: string | null;
  generation_id?: string | null;
  generation_status: string;
  generation_mode?: "draft" | "discussion";
  generation_error: string | null;
  generation_next_attempt_at: string | null;
  delivery_status: string | null;
  delivery_error: string | null;
  repository_versions: { repository_id: string; name: string; commit: string }[];
}
interface Attachment { id: string; name: string; path: string; status: string; error?: string }
interface Message { parent_generation_id?: string | null; id: string; received_at?: string; created_at?: string; author: string; author_name?: string | null; author_avatar_url?: string | null; content: string; content_parts?: MessageTextPart[]; local_prompt?: string | null; local_status?: string | null; local_error?: string | null; rendered_prompt?: string | null; attachments: Attachment[]; deleted: boolean; reactions?: MessageReaction[]; emoji?: MessageReaction[] }
interface OutputFile { path: string; name: string }
const ACTIVE = ["queued", "running", "awaiting_limit", "stopping"];
const textareaClass = "min-h-28 w-full rounded-md border border-border bg-surface p-3 text-text disabled:opacity-60";

function ChatMessageFeed({ unreadAt, chatId, fullscreen, fixedComposer, docked, messages, contextStartedAt, contextAction, info, children, hasOlder, loadingOlder, olderError, loadOlder, onRetryDiscussion, retryDisabled }: {
  chatId: string;
  onRetryDiscussion: (prompt: string) => void;
  retryDisabled: boolean;
  unreadAt?: string | null;
  fullscreen: boolean;
  messages: Message[] | undefined;
  hasOlder: boolean;
  loadingOlder: boolean;
  olderError: boolean;
  loadOlder: () => void;
  contextStartedAt?: string | null;
  contextAction: React.ReactNode;
  info: React.ReactNode;
  fixedComposer: boolean;
  docked: boolean;
  children: (resizePosition: "top" | "bottom", getGrowthBudget?: () => number) => React.ReactNode;
}) {
  const { ref, contentRef, onScroll, following, awayFromBottom, hasUnseen, scrollToBottom, refreshPosition } = useStickToBottom<HTMLDivElement>(messages, messages?.[0]?.id);
  useLayoutEffect(refreshPosition, [fullscreen, refreshPosition]);
  const queryClient = useQueryClient();
  const readSnapshot = useRef<string | null>(null);
  useEffect(() => {
    async function read() {
      if (!unreadAt || readSnapshot.current === unreadAt || !following || document.visibilityState !== "visible" || !ref.current?.clientHeight) return;
      const bounds = ref.current.getBoundingClientRect();
      const viewportBottom = (window.visualViewport?.height ?? window.innerHeight) + (window.visualViewport?.offsetTop ?? 0);
      if (bounds.bottom <= 0 || bounds.top >= viewportBottom || bounds.bottom > viewportBottom + 2) return;
      readSnapshot.current = unreadAt;
      try {
        await api.post(`/chats/${chatId}/read`, { at: unreadAt });
        await queryClient.invalidateQueries({ queryKey: ["chats"] });
      } catch { readSnapshot.current = null; }
    }
    void read();
    document.addEventListener("visibilitychange", read);
    window.addEventListener("scroll", read, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => { void read(); });
    if (ref.current) observer?.observe(ref.current);
    return () => {
      document.removeEventListener("visibilitychange", read);
      window.removeEventListener("scroll", read);
      observer?.disconnect();
    };
  }, [chatId, unreadAt, following, messages, queryClient, ref]);
  const markerIndex = contextStartedAt
    ? (messages ?? []).findIndex((message) => {
      const timestamp = message.created_at ?? message.received_at;
      return timestamp && Date.parse(timestamp) >= Date.parse(contextStartedAt);
    }) : 0;
  const previousContextStart = useRef(contextStartedAt);
  useLayoutEffect(() => {
    if (contextStartedAt && previousContextStart.current !== contextStartedAt) {
      contentRef.current?.querySelector("[data-context-start]")?.scrollIntoView?.({ block: "center" });
    }
    previousContextStart.current = contextStartedAt;
  }, [contextStartedAt, contentRef]);
  const showJump = awayFromBottom || hasUnseen;
  const [growthBudget, setGrowthBudget] = useState(0);
  useLayoutEffect(() => {
    if (!docked) return;
    function measure() { setGrowthBudget(Math.max(0, (ref.current?.clientHeight ?? 0) - 80)); }
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    if (ref.current) observer?.observe(ref.current);
    return () => observer?.disconnect();
  }, [docked, ref]);
  const getGrowthBudget = useCallback(() => growthBudget, [growthBudget]);
  const composer = children(fixedComposer || (fullscreen && following) ? "top" : "bottom",
    docked ? getGrowthBudget : undefined);
  return (
    <div className={cn("flex min-h-0 min-w-0 flex-col", (fullscreen || docked) && "flex-1")} >
      <div className="relative flex min-h-0 flex-1 flex-col">
        <div ref={ref} onScroll={(event) => {
          onScroll();
          if (event.currentTarget.scrollTop < 120 && hasOlder && !loadingOlder && !olderError) loadOlder();
        }} role="region" aria-label="История сообщений"
          tabIndex={0} className={cn("overflow-y-auto [overflow-anchor:none]",
            (fullscreen || docked) ? "min-h-0 flex-1 overscroll-contain" : "overscroll-y-auto h-[65dvh] min-h-64 max-h-[48rem] pr-1 lg:pr-2")}>
          <div ref={contentRef} className={cn((fullscreen || docked) && "flex min-h-full flex-col")}>
            <div className={cn("min-w-0", (fullscreen || docked) && "grow shrink-0 px-3 py-3 lg:px-5")}>
              {hasOlder && <div className="flex justify-center py-2">
                <Button variant="ghost" size="sm" disabled={loadingOlder} onClick={loadOlder}>
                  {loadingOlder ? "Загрузка сообщений…" : olderError ? "Повторить загрузку" : "Загрузить предыдущие сообщения"}
                </Button>
              </div>}
              {olderError && <p role="alert" className="text-small text-danger">Не удалось загрузить предыдущие сообщения</p>}
              {messages?.length === 0 && <p>Сообщений пока нет</p>}
          {messages?.map((message, index) => message.parent_generation_id && messages.some(parent => parent.id === message.parent_generation_id) ? null : <Fragment key={message.id}>
            {message.created_at && calendarDayKey(Date.parse(message.created_at)) !== null
              && calendarDayKey(Date.parse(message.created_at)) !== calendarDayKey(Date.parse(messages[index - 1]?.created_at ?? ""))
              && <DateSeparator at={Date.parse(message.created_at)} className="py-3" />}
            {index === markerIndex && contextAction}
            {message.local_prompt !== undefined && message.local_prompt !== null ? (
            <div key={message.id} className="min-w-0 border-t border-border py-3"><LocalDiscussion chatId={chatId} message={message} followups={messages.filter(item => item.parent_generation_id === message.id)} onRetry={() => onRetryDiscussion(message.local_prompt ?? "")} retryDisabled={retryDisabled} /></div>
          ) : (
            <div key={message.id} className={cn("min-w-0 first:pt-0", continuesMessageGroup(message, messages[index - 1], index === markerIndex) ? "py-1" : "border-t border-border py-3")} >
              {!continuesMessageGroup(message, messages[index - 1], index === markerIndex) && <div className="mb-2 flex min-w-0 items-center gap-2.5">
                <UserAvatar name={message.author_name || message.author} imageUrl={message.author_avatar_url} />
                <span className="min-w-0 break-words text-small font-semibold text-text-2">{message.author_name || message.author}</span>
                <MessageTime value={message.created_at} />
              </div>}
              <MessageText emoji={message.emoji} content={message.content} parts={message.content_parts} />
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
          )}</Fragment>)}
              {(markerIndex === -1 || !messages?.length) && contextAction}
              {info}
            </div>
            {fullscreen && <div className={cn("relative shrink-0 bg-surface", fixedComposer && "lg:sticky lg:bottom-0")}>
              {showJump && <ScrollToBottomButton hasUnseen={hasUnseen} onClick={scrollToBottom}
                className={cn("fixed", fixedComposer && "lg:absolute lg:bottom-full lg:mb-3")} />}
              {composer}
            </div>}
          </div>
        </div>
        {!fullscreen && showJump && <ScrollToBottomButton hasUnseen={hasUnseen} onClick={scrollToBottom} />}
      </div>
      {!fullscreen && <div className={cn(docked && "min-h-0 max-h-[70%] shrink overflow-y-auto overscroll-contain")}>{composer}</div>}
    </div>
  );
}

function ChatDetail({ chatId, onVisibilityChange, visibilityPending, onBack, dockOnMobile }: {
  chatId: string; onVisibilityChange: (id: string, hidden: boolean) => void; visibilityPending: boolean;
  onBack: () => void;
  dockOnMobile: boolean;
}) {
  const queryClient = useQueryClient();
  const uploading = useIsMutating({ mutationKey: ["chat-files", chatId] }) > 0;
  const [fullscreen, setFullscreen] = useState(false);
  const [stopTarget, setStopTarget] = useState<string | null>(null);
  const fixedComposerAllowed = useMediaQuery("(min-width: 1024px) and (min-height: 541px)");
  const [composerHeight, setComposerHeight] = useState<number>();
  const [incomingOpen, setIncomingOpen] = useState(false);
  const docked = dockOnMobile && !fullscreen;
  const syncComposerHeight = fullscreen && fixedComposerAllowed;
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
    refetchInterval: (query) => ACTIVE.includes(query.state.data?.generation_status ?? "") ? 2000 : 10000,
  });
  const messages = useChatMessages<Message>(chatId, ACTIVE.includes(chat.data?.generation_status ?? ""));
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
  useEffect(() => {
    if (chat.data?.llm_account_id) void queryClient.invalidateQueries({ queryKey: ["llm-accounts"] });
  }, [chat.data?.llm_account_id, chat.data?.generation_status, queryClient]);
  const editor = useChatComposer(chatId, chat.data);
  const { draft, prompt, setDraft, setPrompt, flush: flushComposer, acceptGeneratedDraft } = editor;
  const dirty = editor.dirtyDraft || editor.dirtyPrompt;
  const [promptOpen, setPromptOpen] = useState(false);
  const [variablesOpen, setVariablesOpen] = useState(false);
  const promptControls = useRef<ChatPromptControls>(null);
  const [draftOpen, setDraftOpen] = useState(false);
  const [incoming, setIncoming] = useState("");
  const previousStatus = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!chat.data) return;
    const finished = previousStatus.current !== undefined
      && ACTIVE.includes(previousStatus.current) && !ACTIVE.includes(chat.data.generation_status);
    if (finished) {
      if (chat.data.generation_status === "idle" && chat.data.generation_mode !== "discussion"
        && chat.data.generation_id && !draft.trim()) {
        const generationId = chat.data.generation_id;
        void flushComposer().catch(() => {}).then(() =>
          api.get<{content: string; draft: string}>(`/chats/${chatId}/generations/${generationId}/result`)
        ).then(result => {
          const current = queryClient.getQueryData<Chat>(["chat", chatId]);
          if (current?.generation_id === generationId && current.generation_status === "idle") {
            return acceptGeneratedDraft(result.content, result.draft);
          }
        }).catch(toastError("Ответ сохранён в истории, но не удалось заполнить пустой черновик"));
      }
      void queryClient.invalidateQueries({ queryKey: ["chat", chatId, "messages"] });
    }
    previousStatus.current = chat.data.generation_status;
  }, [chat.data, dirty, chatId, queryClient, draft, flushComposer, acceptGeneratedDraft]);
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["chat", chatId] });
    void queryClient.invalidateQueries({ queryKey: ["chats"] });
  };
  const resetContext = useMutation({
    mutationFn: () => api.post<Chat>(`/chats/${chatId}/reset-context`),
    onSuccess: (updated) => { queryClient.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось сбросить контекст"),
  });
  const stop = useMutation({
    mutationFn: (generationId: string) => api.post<Chat>(`/chats/${chatId}/stop`, { generation_id: generationId }),
    onSuccess: (updated) => { queryClient.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось остановить генерацию"),
  });
  const save = useMutation({
    mutationFn: (choice?: "local" | "server") => choice ? editor.resolveConflict(choice) : editor.flush(),
    onSuccess: refresh,
    onError: toastError("Не удалось сохранить черновик"),
  });
  const generate = useMutation({
    mutationFn: () => editor.runAction(async () => {
      await editor.flush();
      return api.post<Chat>(`/chats/${chatId}/generate`, { prompt });
    }),
    onSuccess: (updated) => { queryClient.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось начать генерацию"),
  });
  const discuss = useMutation({
    mutationFn: ({ text, clearPrompt }: { text: string; clearPrompt?: boolean }) => editor.runAction(async (revision) => {
      await editor.flush();
      const current = queryClient.getQueryData<Chat>(["chat", chatId]);
      const updated = current?.generation_id && ACTIVE.includes(current.generation_status)
        ? await api.post<Chat>(`/chats/${chatId}/followups`, { prompt: text, generation_id: current.generation_id })
        : await api.post<Chat>(`/chats/${chatId}/generate`, { prompt: text, mode: "discussion" });
      const cleared = clearPrompt && editor.clearPrompt(revision.prompt, prompt);
      return { updated, cleared };
    }),
    onSuccess: ({ updated, cleared }) => { if (cleared) setPromptOpen(false); queryClient.setQueryData(["chat", chatId], updated); refresh(); },
    onError: toastError("Не удалось отправить промпт в локальное обсуждение"),
  });
  const send = useMutation({
    mutationFn: () => editor.runAction(async (revision) => {
      await editor.flush();
      await api.post<Message>(`/chats/${chatId}/send`);
      await queryClient.cancelQueries({ queryKey: ["chat", chatId], exact: true });
      queryClient.setQueryData<Chat>(["chat", chatId], (current) => current ? { ...current, draft: "", draft_attachments: [] } : current);
      editor.acceptDraft("", revision.draft);
    }),
    onSuccess: () => { setDraftOpen(false); refresh(); },
    onError: (error) => { toastError("Не удалось отправить сообщение")(error); refresh(); },
  });
  const resolve = useMutation({
    mutationFn: (wasSent: boolean) => editor.runAction(async (revision) => {
      const updated = await api.post<Chat>(`/chats/${chatId}/delivery/resolve`, { was_sent: wasSent });
      editor.acceptDraft(updated.draft, revision.draft);
      return updated;
    }),
    onSuccess: refresh,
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
  const canResetContext = !chat.data.slack_team_id || !chat.data.slack_thread_ts;
  const controlsBusy = uploading || editor.actionPending || resetContext.isPending || uncertain || save.isPending || generate.isPending || discuss.isPending || send.isPending;
  const busy = controlsBusy || active;
  const discussBusy = controlsBusy || chat.data.generation_status === "stopping";
  const fieldsBusy = resetContext.isPending || uncertain || Boolean(editor.conflict);
  const hasGenerationMessage = messages.data?.some(item => item.id === chat.data.generation_id);
  const lastLoadedAt = (messages.data ?? []).reduce((latest, item) => Math.max(latest, Date.parse(item.created_at ?? "") || 0, Date.parse(item.received_at ?? "") || 0), 0);
  const latestResponseLoaded = chat.data.unread_at === chat.data.response_completed_at
    && (chat.data.generation_mode !== "discussion" || messages.data?.some(item => item.id === chat.data.generation_id && item.local_status === "idle"));
  const readyToRead = Boolean(messages.data && !messages.catchingUp && !messages.isError
    && (latestResponseLoaded || (chat.data.unread_at != null && messages.expiredUnreadAt === chat.data.unread_at) || Date.parse(chat.data.unread_at ?? "") <= lastLoadedAt));
  const chatInfo = <div className="space-y-3 break-words [overflow-wrap:anywhere]">
      {chat.data.generation_id && ACTIVE.includes(chat.data.generation_status) && chat.data.generation_mode !== "discussion" && !hasGenerationMessage && <ChatActivity chatId={chatId} generationId={chat.data.generation_id} active />}
      {chat.data.generation_id && !ACTIVE.includes(chat.data.generation_status) && chat.data.generation_mode !== "discussion" && !hasGenerationMessage && <ChatActivityHistory chatId={chatId} generationId={chat.data.generation_id} />}
      {messages.isLoading && <p role="status">Загрузка сообщений…</p>}
      {messages.isError && <p role="alert">Не удалось загрузить сообщения</p>}
      {chat.data.repository_versions.length > 0 && (
        <details><summary>Версии кода для последнего ответа</summary>
          {chat.data.repository_versions.map((repo) => <p key={repo.repository_id} className="break-all">{repo.name}: {repo.commit}</p>)}
        </details>
      )}
      {outputs.isError && <p role="alert">Не удалось загрузить файлы ответа</p>}
      <ChatResponseFiles chatId={chatId} files={outputs.data ?? []} disabled={uncertain} />
      {chat.data.generation_status === "awaiting_limit" && <p role="status">
        Ожидание доступного лимита LLM. Запрос продолжится автоматически.
      </p>}
      {chat.data.generation_status === "stopping" && chat.data.generation_error && <p role="alert">{chat.data.generation_error}</p>}
      {chat.data.generation_status === "stopped" && <p role="status">Генерация остановлена пользователем</p>}
      {chat.data.generation_status === "failed" && <p role="alert">{chat.data.generation_error ?? "Ошибка генерации"}</p>}
      {uncertain && <Card role="alert">
        <p>Результат предыдущей отправки неизвестен. Проверьте переписку в Slack и укажите результат.</p>
        <div className="mt-3 flex flex-wrap gap-2">
          <Button size="compact" variant="secondary" className="h-auto min-h-8! whitespace-normal" disabled={resolve.isPending} onClick={() => resolve.mutate(true)}><Check aria-hidden="true" /> Сообщение отправлено</Button>
          <Button size="compact" variant="secondary" className="h-auto min-h-8! whitespace-normal" disabled={resolve.isPending} onClick={() => resolve.mutate(false)}><X aria-hidden="true" /> Сообщение не отправлено</Button>
        </div>
      </Card>}
      {chat.data.delivery_status === "failed" && <p role="alert">{chat.data.delivery_error}</p>}
  </div>;
  function incomingEditor(resizePosition: "top" | "bottom", getGrowthBudget?: () => number) {
    return <FieldActions matchActionsHeight={docked} resizePosition={resizePosition} actions={
        <FieldActionButton label="Добавить сообщение" icon={<MessageSquarePlus aria-hidden="true" />} variant="secondary"
          disabled={!incoming.trim() || addMessage.isPending} onClick={() => addMessage.mutate()} />
      }>
        <ResizableTextarea getGrowthBudget={getGrowthBudget} resizePosition={resizePosition} resizeLabel="Изменить высоту сообщения собеседника" clearLabel="Очистить сообщение собеседника" onClear={() => setIncoming("")}
          id="chat-incoming" aria-label="Сообщение собеседника" placeholder="Сообщение собеседника"
          value={incoming} onChange={(event) => setIncoming(event.target.value)} className={textareaClass} />
      </FieldActions>;
  }
  return (
    <Card role="region" aria-label="Переписка" className={cn("flex min-w-0 flex-col gap-4 p-3 lg:p-4",
      docked && "h-full min-h-0 gap-0 rounded-none border-x border-y-0 border-border p-0",
      fullscreen && "fixed inset-0 z-40 h-dvh gap-0 rounded-none border-0 bg-surface p-0 lg:p-0")}>
      <ConfirmDialog open={stopTarget !== null} onOpenChange={(open) => { if (!open) setStopTarget(null); }}
        title="Остановить генерацию ответа?"
        description="Текущий запрос будет прерван. Прежний черновик сохранится. Уже выполненные действия инструментов не отменятся."
        confirmLabel="Остановить" danger pending={stop.isPending}
        onConfirm={() => {
          if (!stopTarget || stop.isPending) return;
          const generationId = stopTarget;
          setStopTarget(null);
          stop.mutate(generationId);
        }} />
      <div role="group" aria-label="Заголовок переписки" className={cn("@container flex min-w-0 flex-col gap-1", docked && "shrink-0 border-b border-border px-3 py-1", fullscreen && "shrink-0 border-b border-border px-3 py-1 lg:px-4")}>
        <div className="flex min-w-0 items-center gap-2">
          {!fullscreen && <Button variant="ghost" size="responsive" className="md:hidden"
            aria-label="К списку чатов" title="К списку чатов" onClick={onBack}>
            <ArrowLeft aria-hidden="true" />
          </Button>}
          <h2 className="min-w-0 flex-1 line-clamp-2 text-body-lg font-semibold leading-snug [overflow-wrap:anywhere]" title={chat.data.title}>{chat.data.title}</h2>
          <div className="flex shrink-0 items-center gap-2">
            {chat.data.hidden && <VisibilityButton isHidden label="Вернуть чат в список"
              size="responsive" disabled={visibilityPending} onClick={() => onVisibilityChange(chatId, false)} />}
            {active && chat.data.generation_id && <StopActionButton compact
              label={stop.isPending || chat.data.generation_status === "stopping" ? "Останавливаем…" : "Остановить"}
              ariaLabel={stop.isPending || chat.data.generation_status === "stopping" ? "Останавливаем генерацию" : "Остановить генерацию"}
              title={stop.isPending || chat.data.generation_status === "stopping" ? "Останавливаем генерацию…" : "Остановить генерацию"}
              pending={stop.isPending || chat.data.generation_status === "stopping"}
              onClick={() => setStopTarget(chat.data.generation_id ?? null)} />}
            {canResetContext && <ResetContextButton compact pending={resetContext.isPending} disabled={busy}
              onReset={() => resetContext.mutate()} />}
            <FullscreenButton fullscreen={fullscreen} onClick={() => setFullscreen((prev) => !prev)} className="size-7 min-h-0! min-w-0!" />
          </div>
        </div>
        {chat.data.hidden && <Badge tone="neutral" className="self-start">Скрытый чат</Badge>}
        {fullscreen && <div className="w-full min-w-0"><ChatLlmAccountBadge accountId={chat.data.llm_account_id} /></div>}
      </div>
      <ChatMessageFeed unreadAt={readyToRead ? chat.data.unread_at : undefined} onRetryDiscussion={(text) => discuss.mutate({ text })} retryDisabled={busy} info={chatInfo} chatId={chatId} docked={docked} fullscreen={fullscreen} fixedComposer={docked || syncComposerHeight} messages={messages.data}
        hasOlder={messages.hasOlder} loadingOlder={messages.loadingOlder} olderError={messages.olderError} loadOlder={() => messages.loadOlder()}
        contextStartedAt={chat.data.context_started_at}
        contextAction={canResetContext && <ContextResetMarker
          timestamp={chat.data.context_started_at} pending={resetContext.isPending} disabled={busy}
          onReset={() => resetContext.mutate()} />}>
      {(resizePosition, getGrowthBudget) => (
      <ComposerPanel className={cn("flex flex-col gap-4 p-3 lg:p-4",
        docked ? "gap-2 p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] [&_textarea]:min-h-16 [&_button[data-field-action]]:min-w-11" : fullscreen ? "gap-2" : "-mx-3 -mb-3 rounded-b-lg lg:-mx-4 lg:-mb-4")}>
      {!chat.data.slack_team_id && (docked ? <ExpandableComposer label="Сообщение собеседника"
        preview={incoming} open={incomingOpen} onOpenChange={(open) => {
          setIncomingOpen(open);
          if (open) { setPromptOpen(false); setDraftOpen(false); }
        }}>
        {incomingEditor(resizePosition, getGrowthBudget)}
      </ExpandableComposer> : incomingEditor(resizePosition, getGrowthBudget))}
      <div className={cn("grid grid-cols-1 gap-4", docked && "grid-cols-1 gap-2", fullscreen && "gap-3 lg:grid-cols-2 lg:[--field-min-height:148px] lg:short:[--field-min-height:124px]")}>
      <div className="flex min-w-0 flex-col gap-2">
      <ExpandableComposer label="Промт для ответа" preview={prompt} open={promptOpen} onOpenChange={(open) => { setPromptOpen(open); if (open && docked) setIncomingOpen(false); }}
        footer={<button type="button" className="touch-hit inline-flex items-center gap-1 text-caption text-text-3"
          disabled={fieldsBusy} aria-expanded={variablesOpen} onClick={() => setVariablesOpen(!variablesOpen)}>
          <Braces className="size-3" /> Переменные
        </button>}>
      <FieldActions matchActionsHeight resizePosition={resizePosition} actions={<>
        <FieldActionButton label="Сформировать ответ" icon={<Sparkles aria-hidden="true" />} variant="secondary"
          disabled={busy} onClick={() => { setIncomingOpen(false); setDraftOpen(true); generate.mutate(); }} />
        <FieldActionButton label="Обсудить в чате" icon={<MessageSquarePlus aria-hidden="true" />}
          disabled={(!prompt.trim() && !chat.data.prompt_attachments?.length) || discussBusy} onClick={() => discuss.mutate({ text: prompt.trim() || "Изучи прикреплённые файлы.", clearPrompt: true })}
          title="Обсудить в чате — локальное обсуждение, не отправляется в Slack" />
        <FieldActionButton label="Предпросмотр" icon={<Eye aria-hidden="true" />} variant="secondary"
          disabled={fieldsBusy} onClick={() => promptControls.current?.preview()} />
      </>}>
        <ChatPromptInput getGrowthBudget={getGrowthBudget} floatingExtras={docked} ref={promptControls} variablesOpen={variablesOpen} onVariablesOpenChange={setVariablesOpen} chatId={chatId} resizePosition={resizePosition} height={syncComposerHeight ? composerHeight : undefined}
          onHeightChange={syncComposerHeight ? setComposerHeight : undefined} resizeLabel="Изменить высоту поля промпта" clearLabel="Очистить промпт"
          bottomLeftAction={<ChatUploadButton chatId={chatId} prompt disabled={fieldsBusy} />}
          id="chat-prompt" aria-label="Промт для ответа"
          placeholder="Промт для ответа. /команда аргументы, {{chat.title}}, {{session.id}}. Можно оставить пустым"
          value={prompt} onValueChange={setPrompt} disabled={fieldsBusy}
          enterKeyHint="send" title="Enter — обсудить в чате; Ctrl+Enter — новая строка"
          onSubmit={() => { if (!discussBusy && (prompt.trim() || chat.data.prompt_attachments?.length)) discuss.mutate({ text: prompt.trim() || "Изучи прикреплённые файлы.", clearPrompt: true }); }}
          className={cn(textareaClass, "min-h-16")} />
      </FieldActions>
      <SelectedChatFiles chatId={chatId} target="prompt" paths={chat.data.prompt_attachments ?? []} disabled={fieldsBusy} />
      </ExpandableComposer>
      </div>
      <div className="flex min-w-0 flex-col gap-2">
      <ExpandableComposer label="Черновик ответа" preview={mentionEditor(draft, mentionUsers.data ?? []).text}
        icon={<Save className="size-3.5 shrink-0" />} open={draftOpen} onOpenChange={(open) => { setDraftOpen(open); if (open && docked) setIncomingOpen(false); }}>
      <FieldActions matchActionsHeight resizePosition={resizePosition} actions={<>
        <FieldActionButton label="Сохранить черновик" icon={<Save aria-hidden="true" />} variant="secondary"
          disabled={!dirty || controlsBusy} onClick={() => save.mutate()} />
        <FieldActionButton label={chat.data.slack_team_id ? "Отправить в Slack" : "Отправить"}
          icon={<Send aria-hidden="true" />} disabled={(!draft.trim() && !chat.data.draft_attachments?.length) || busy} onClick={() => send.mutate()} />
      </>}>
        <MentionTextarea getGrowthBudget={getGrowthBudget} floatingSuggestions={docked} ownUserId={slackProfile.data?.slack_user_id ?? undefined} users={mentionUsers.data ?? []}
          resizePosition={resizePosition} height={syncComposerHeight ? composerHeight : undefined}
          onHeightChange={syncComposerHeight ? setComposerHeight : undefined} resizeLabel="Изменить высоту поля черновика" clearLabel="Очистить черновик ответа"
          bottomLeftAction={<DraftAttachButton chatId={chatId} files={outputs.data ?? []} selected={chat.data.draft_attachments ?? []} disabled={fieldsBusy} />}
          id="chat-draft" aria-label="Черновик ответа" placeholder="Черновик ответа. Отредактируйте или напишите сообщение"
          value={draft} onValueChange={setDraft} disabled={fieldsBusy}
          enterKeyHint="send" title="Enter — отправить сообщение; Ctrl+Enter — новая строка"
          onSubmit={() => { if (!busy && (draft.trim() || chat.data.draft_attachments?.length)) send.mutate(); }}
          className={cn(textareaClass, "min-h-16")} />
      </FieldActions>
      <SelectedChatFiles chatId={chatId} target="draft" paths={chat.data.draft_attachments ?? []} disabled={fieldsBusy} />
      </ExpandableComposer>
      </div>
      </div>
      {editor.conflict && <div role="alert" className="min-w-0 space-y-2 break-words text-small">
        <p>Текст на сервере изменён. Ваша копия сохранена в этом браузере.</p>
        <details><summary>Текст на сервере</summary><pre className="whitespace-pre-wrap break-words">{editor.conflict.prompt}</pre><pre className="whitespace-pre-wrap break-words">{editor.conflict.draft}</pre></details>
        <button type="button" disabled={save.isPending || editor.actionPending} onClick={() => save.mutate("server")}>Использовать серверный текст</button>{" "}
        <button type="button" disabled={save.isPending || editor.actionPending} onClick={() => save.mutate("local")}>Сохранить мой вариант</button>
      </div>}
      {!editor.conflict && (editor.saving || editor.saved || editor.error) && <div aria-live="polite" className="min-w-0 break-words text-small text-text-muted">
        {editor.error ? <span className="text-danger">Не удалось сохранить. Текст остаётся {editor.localCopy ? "в этом браузере" : "в этой вкладке"}. <button type="button" className="underline" onClick={() => save.mutate()}>Повторить сохранение</button></span>
          : editor.saving ? "Сохранение…" : "Сохранено"}
      </div>}
      </ComposerPanel>
      )}
      </ChatMessageFeed>
    </Card>
  );
}


function ChatListGroup({ title, chats, selected, onSelect, onVisibilityChange, visibilityPending }: {
  title: string;
  chats: Chat[];
  selected: string | null;
  onSelect: (id: string) => void;
  onVisibilityChange: (id: string, hidden: boolean) => void;
  visibilityPending: boolean;
}) {
  return (
    <CollapsibleSection title={title} count={chats.length} storageKey={`chat-group:${title}`}>
      {chats.length === 0 && <p className="px-2 py-2 text-small text-text-3">Нет чатов</p>}
      {chats.map((chat) => {
        const Icon = chat.slack_team_id && chat.slack_thread_ts ? Hash : MessageCircle;
        return (
          <div key={chat.id} className={cn("flex min-w-0 items-center rounded-md",
            selected === chat.id && "bg-accent-tint")}>
            <Button variant="ghost" aria-label={chat.title} aria-pressed={selected === chat.id}
              className={cn("h-auto min-h-11 min-w-0 flex-1 justify-start whitespace-normal px-2 py-3 text-left font-medium",
                selected === chat.id && "bg-accent-tint text-accent hover:bg-accent-tint hover:text-accent")}
              onClick={() => onSelect(chat.id)}>
              <span className="relative inline-flex size-4 shrink-0 items-center justify-center">
                <Icon aria-hidden="true" className="size-4" />
                {chat.unread && <span aria-label="Непрочитанные сообщения"
                  className={cn("absolute -right-0.5 -top-0.5 size-2 rounded-full bg-red-500 ring-2",
                    selected === chat.id ? "ring-accent-tint" : "ring-surface")} />}
              </span>
              <span className="flex min-w-0 flex-1 flex-col items-start gap-1">
                <span title={chat.title} className="min-w-0 line-clamp-2 [overflow-wrap:anywhere]">{chat.slack_team_id && chat.slack_thread_ts ? chat.title.replace(/^#/, "") : chat.title}</span>
                <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-caption font-normal text-text-3">
                  <MessageTime value={chat.last_message_at} withDate />
                  <ChatAutosaveIndicator chatId={chat.id} />
                </span>
              </span>
            </Button>
            <VisibilityButton isHidden={chat.hidden ?? false}
              label={chat.hidden ? `Вернуть чат «${chat.title}» в список` : `Скрыть чат «${chat.title}»`}
              disabled={visibilityPending} className="shrink-0"
              onClick={() => onVisibilityChange(chat.id, !chat.hidden)} />
          </div>
        );
      })}
    </CollapsibleSection>
  );
}

export function ChatsPage() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [title, setTitle] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [listVisible, setListVisible] = useState(true);
  const detailRef = useRef<HTMLDivElement>(null);
  const compactLayout = useMediaQuery("(max-width: 767px)");
  const mobileConversation = Boolean(selected && !listVisible && compactLayout);
  const pageRef = useRef<HTMLDivElement>(null);
  const availableHeight = useAvailableViewportHeight(pageRef, mobileConversation);
  useLayoutEffect(() => {
    if (selected && !listVisible && compactLayout) {
      detailRef.current?.scrollIntoView?.({ block: "start" });
    }
  }, [selected, listVisible, compactLayout]);
  function selectChat(id: string) {
    setSelected(id);
    setListVisible(false);
  }
  const selectedChat = useQuery({
    queryKey: ["chat", selected],
    queryFn: () => api.get<Chat>(`/chats/${selected}`),
    enabled: selected !== null,
  });
  const chats = useQuery({
    queryKey: ["chats", search, showHidden], queryFn: () => api.get<Chat[]>("/chats", { search, include_hidden: showHidden }), refetchInterval: 10000,
  });
  const unreadChats = useQuery({
    queryKey: ["chats", "unread-count"],
    queryFn: () => api.get<{ count: number }>("/chats/unread-count"),
    refetchInterval: 10000,
    refetchIntervalInBackground: true,
  });
  useChatUnreadNotification((unreadChats.data?.count ?? 0) > 0);
  const visibility = useMutation({
    mutationFn: ({ id, hidden }: { id: string; hidden: boolean }) => api.put<Chat>(`/chats/${id}/visibility`, { hidden }),
    onSuccess: (chat) => {
      queryClient.setQueryData(["chat", chat.id], chat);
      void queryClient.invalidateQueries({ queryKey: ["chats"] });
    },
    onError: toastError("Не удалось изменить видимость чата"),
  });
  const changeVisibility = (id: string, hidden: boolean) => visibility.mutate({ id, hidden });
  const create = useMutation({
    mutationFn: () => api.post<Chat>("/chats", { title }),
    onSuccess: (chat) => { setTitle(""); setSearch(""); selectChat(chat.id); void queryClient.invalidateQueries({ queryKey: ["chats"] }); },
    onError: toastError("Не удалось создать чат"),
  });
  const personal = (chats.data ?? []).filter((chat) => !chat.slack_team_id || !chat.slack_thread_ts);
  const channels = (chats.data ?? []).filter((chat) => chat.slack_team_id && chat.slack_thread_ts);
  return (
    <div ref={pageRef} style={{ height: availableHeight }} className={cn(PAGE_ROOT, mobileConversation && "min-h-0 overflow-hidden short:h-full")}>
      <PageHeader title="Чаты" actions={<ChatLlmAccountBadge accountId={selectedChat.data?.llm_account_id} />}
        actionsClassName="w-full min-w-0 max-w-full lg:w-auto lg:max-w-[75%]" />
      <div className={cn(PAGE_BODY, "px-3 lg:px-8", mobileConversation && "flex min-h-0 flex-col overflow-hidden p-0 short:flex-1 short:overflow-hidden")}>
        <div className={cn(selected && !listVisible && "hidden md:block")}><SearchInput id="chat-search" aria-label="Поиск по чатам" placeholder="Название чата или текст сообщения…" value={search}
          onChange={(event) => setSearch(event.target.value)} onClear={() => setSearch("")} />
        <div className="mt-3 flex min-h-11 items-center gap-3">
          <Switch id="show-hidden-chats" checked={showHidden} onCheckedChange={setShowHidden} />
          <Label htmlFor="show-hidden-chats" className="cursor-pointer text-small text-text-2">Показать скрытые</Label>
        </div>
        </div>
        <div className={cn("mt-4 grid min-w-0 items-start gap-4 md:grid-cols-[minmax(180px,280px)_minmax(0,1fr)]", mobileConversation && "mt-0 flex min-h-0 flex-1 flex-col items-stretch gap-0")}>
          <Card className={cn("flex min-w-0 flex-col gap-4 p-2", selected && !listVisible && "hidden md:flex")}>
            {chats.isError && <p role="alert">Не удалось загрузить чаты</p>}
            {chats.isLoading && <p role="status">Загрузка чатов…</p>}
            {!chats.isLoading && !chats.isError && <>
              <ChatListGroup title="Личные" chats={personal} selected={selected} onSelect={selectChat} onVisibilityChange={changeVisibility} visibilityPending={visibility.isPending} />
              <div className="border-t border-border pt-2">
                <ChatListGroup title="Каналы" chats={channels} selected={selected} onSelect={selectChat} onVisibilityChange={changeVisibility} visibilityPending={visibility.isPending} />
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
          {selected ? <div ref={detailRef} className={cn("min-w-0", mobileConversation && "min-h-0 flex-1 bg-bg px-2", listVisible && "hidden md:block")}><ChatDetail key={selected} chatId={selected} onVisibilityChange={changeVisibility} visibilityPending={visibility.isPending} onBack={() => setListVisible(true)} dockOnMobile={mobileConversation} /></div> : <Card>
            <EmptyState icon={MessagesSquare} title="Выберите чат"
              hint="Выберите личную переписку или обсуждение в канале из списка." />
          </Card>}
        </div>
      </div>
    </div>
  );
}
